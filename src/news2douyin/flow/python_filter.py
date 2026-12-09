"""Version 1 Python filters. Only the isolated child parses or runs uploaded code."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import subprocess
import sys
import threading

MAX_SOURCE_BYTES = 16 * 1024
MAX_PARAMS_BYTES = 16 * 1024
MAX_BATCH_BYTES = 1024 * 1024
MAX_BATCH_ROWS = 300
MAX_ROWS = 2000
MAX_REASON = 400
_SLOTS = threading.BoundedSemaphore(2)


def _json_bytes(value):
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError('输入须为有效的 JSON 数据') from exc


def _request_prefix(source, params):
    if not isinstance(source, str) or not source.strip() or len(source.encode()) > MAX_SOURCE_BYTES:
        raise ValueError('过滤器须为不超过 16 KiB 的 UTF-8 Python 源码')
    if not isinstance(params, dict):
        raise ValueError('策略参数须为 JSON 对象')
    options = _json_bytes(params)
    if len(options) > MAX_PARAMS_BYTES:
        raise ValueError('策略参数超过 16 KiB')
    return b'{"source":' + _json_bytes(source) + b',"params":' + options + b',"observations":['


def _run(prefix, rows):
    if sys.platform != 'linux':
        raise ValueError('上传的 Python 过滤器需要 Linux 隔离执行器')
    if not _SLOTS.acquire(timeout=5):
        raise ValueError('Python 过滤器执行器忙，请稍后重试')
    try:
        result = subprocess.run(
            [sys.executable, '-I', '-S', '-B', str(Path(__file__).resolve())],
            input=prefix + b','.join(rows) + b']}', stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd='/', env={}, close_fds=True, timeout=4, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Python 过滤器执行超时') from exc
    except OSError as exc:
        raise ValueError('Python 过滤器执行器启动失败') from exc
    finally:
        _SLOTS.release()
    if result.returncode or not result.stdout:
        raise ValueError('Python 过滤器执行器中断或达到资源上限')
    try:
        response = json.loads(result.stdout)
    except (ValueError, UnicodeError) as exc:
        raise ValueError('Python 过滤器执行器返回无效数据') from exc
    if 'error' in response:
        raise ValueError(response['error'])
    return [(decision, reason) for decision, reason in response['results']]


def validate_source(source: str) -> None:
    """Check the declaration without calling match or importing any uploaded module."""
    _run(_request_prefix(source, {}), [])


def evaluate_rows(source: str, observations: list[dict], params: dict) -> list[tuple[bool | None, str]]:
    """One decision/reason per row. None marks a row error; batch failures raise ValueError."""
    prefix = _request_prefix(source, params)
    if not isinstance(observations, list) or len(observations) > MAX_ROWS:
        raise ValueError('一次最多评估 2000 条观测')
    results = []
    rows = []
    size = len(prefix) + 2
    for item in observations:
        if not isinstance(item, dict):
            raise ValueError('观测须为 JSON 对象')
        encoded = _json_bytes(item)
        if len(prefix) + len(encoded) + 2 > MAX_BATCH_BYTES:
            raise ValueError('单条观测超过执行器输入上限')
        if rows and (len(rows) == MAX_BATCH_ROWS or size + len(encoded) + 1 > MAX_BATCH_BYTES):
            results.extend(_run(prefix, rows))
            rows, size = [], len(prefix) + 2
        rows.append(encoded)
        size += len(encoded) + 1
    if rows or not observations:
        results.extend(_run(prefix, rows))
    return results


def evaluate(source: str, observations: list[dict], params: dict) -> list[tuple[bool, str]]:
    results = []
    for decision, reason in evaluate_rows(source, observations, params):
        if decision is None:
            raise ValueError(reason)
        results.append((decision, reason))
    return results


# Child-only implementation. Attribute access is allowed only as the callee of a
# whitelisted data method. JSON values and literals are the only user data types.
_ALLOWED = {
    ast.Assign, ast.If, ast.For, ast.Return, ast.Name, ast.Constant, ast.Subscript,
    ast.Tuple, ast.List, ast.Dict, ast.Load, ast.Store, ast.BoolOp, ast.And, ast.Or,
    ast.UnaryOp, ast.Not, ast.USub, ast.Compare, ast.In, ast.NotIn, ast.Eq, ast.NotEq,
    ast.Is, ast.IsNot, ast.Lt, ast.Gt, ast.LtE, ast.GtE, ast.IfExp, ast.Call,
    ast.Attribute, ast.BinOp, ast.Add,
}
_METHOD_ARITY = {'get': (1, 2), 'casefold': (0,), 'lower': (0,), 'upper': (0,),
                 'strip': (0,), 'startswith': (1,), 'endswith': (1,)}


def _error(node, message):
    raise ValueError(f'第 {getattr(node, "lineno", 1)} 行：{message}')


def _without_docstring(statements):
    if (statements and isinstance(statements[0], ast.Expr)
            and isinstance(statements[0].value, ast.Constant) and type(statements[0].value.value) is str):
        return statements[1:]
    return statements


def _returns(statements):
    return any(isinstance(node, ast.Return) or
               (isinstance(node, ast.If) and _returns(node.body) and _returns(node.orelse))
               for node in statements)


def _validate(tree):
    statements = _without_docstring(tree.body)
    if len(statements) != 1 or not isinstance(statements[0], ast.FunctionDef):
        raise ValueError('文件须包含一个 match(observation, params) 函数')
    fn = statements[0]
    args = fn.args
    if (fn.name != 'match' or [a.arg for a in args.args] != ['observation', 'params']
            or args.posonlyargs or args.kwonlyargs or args.vararg or args.kwarg or args.defaults
            or fn.decorator_list or fn.returns or getattr(fn, 'type_params', [])
            or any(a.annotation for a in args.args)):
        _error(fn, '请使用签名 def match(observation, params)，无需装饰器、类型标注或默认值')
    body = _without_docstring(fn.body)
    nodes = [node for stmt in body for node in ast.walk(stmt)]
    if len(nodes) > 600:
        raise ValueError('过滤器语句过多')
    calls = {node.func for node in nodes if isinstance(node, ast.Call)}
    parameters = {'observation', 'params'}
    local_names = {node.id for node in nodes if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
    for node in nodes:
        if type(node) not in _ALLOWED:
            _error(node, f'不支持该语法 {type(node).__name__}')
        if isinstance(node, (ast.Assign, ast.For)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                _error(node, '仅可给单个局部变量赋值')
        if isinstance(node, ast.For) and any(isinstance(child, ast.For) and child is not node for child in ast.walk(node)):
            _error(node, '不支持嵌套循环')
        if isinstance(node, ast.Name):
            if node.id.startswith('_') or node.id not in parameters | local_names | {'len'}:
                _error(node, '未知或保留的名称')
            if isinstance(node.ctx, ast.Store) and node.id in parameters | {'len'}:
                _error(node, '请使用独立的局部变量名')
        if isinstance(node, ast.Constant) and type(node.value) not in (str, int, float, bool, type(None)):
            _error(node, '常量须为文本、数值、布尔值或 None')
        if isinstance(node, ast.Dict) and any(key is None for key in node.keys):
            _error(node, '不支持字典解包')
        if isinstance(node, ast.Attribute) and (node not in calls or node.attr not in _METHOD_ARITY):
            _error(node, '仅支持 get、大小写、strip、startswith 和 endswith 数据方法')
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                arity = _METHOD_ARITY.get(node.func.attr, ())
            elif isinstance(node.func, ast.Name) and node.func.id == 'len':
                arity = (1,)
            else:
                _error(node, '仅可调用 len 和允许的数据方法')
            if node.keywords or len(node.args) not in arity:
                _error(node, '方法或参数数量不受支持')
        if isinstance(node, ast.Return) and (not isinstance(node.value, ast.Tuple) or len(node.value.elts) != 2):
            _error(node, 'return 需要返回两个值：布尔值和理由')
    if not _returns(body):
        _error(fn, '每条执行路径都需要返回判定和理由')


def _add(left, right):
    if type(left) is str and type(right) is str and len(left) + len(right) <= 65_536:
        return left + right
    if type(left) in (int, float) and type(right) in (int, float):
        return left + right
    raise ValueError('加法仅支持数值或总长不超过 65536 字符的文本')


def _values(values):
    if type(values) not in (list, tuple) or len(values) > 256:
        raise ValueError('循环仅支持最多 256 项的列表或元组')
    return values


class _BudgetedOperations(ast.NodeTransformer):
    def visit_BinOp(self, node):
        self.generic_visit(node)
        return ast.copy_location(ast.Call(ast.Name('_add', ast.Load()), [node.left, node.right], []), node)

    def visit_For(self, node):
        self.generic_visit(node)
        node.iter = ast.copy_location(ast.Call(ast.Name('_values', ast.Load()), [node.iter], []), node.iter)
        return node


def _child_main():
    import resource

    limits = ((resource.RLIMIT_CPU, 2), (resource.RLIMIT_AS, 192 * 1024**2),
              (resource.RLIMIT_FSIZE, 0), (resource.RLIMIT_CORE, 0))
    for name, cap in limits:
        _, hard = resource.getrlimit(name)
        bound = min(hard, cap) if hard != resource.RLIM_INFINITY else cap
        resource.setrlimit(name, (bound, bound))
    raw = sys.stdin.buffer.read(MAX_BATCH_BYTES + 1)
    if len(raw) > MAX_BATCH_BYTES:
        raise ValueError('执行批次过大')
    payload = json.loads(raw)
    try:
        tree = ast.parse(payload['source'])
    except SyntaxError as exc:
        raise ValueError(f'第 {exc.lineno or 1} 行：Python 语法错误') from exc
    _validate(tree)
    # Only this short-lived, resource-limited process compiles the checked AST.
    tree = ast.fix_missing_locations(_BudgetedOperations().visit(tree))
    scope = {'__builtins__': {'len': len}, '_add': _add, '_values': _values}
    exec(compile(tree, '<subscription-filter>', 'exec'), scope)
    results = []
    for item in payload['observations']:
        try:
            decision, reason = scope['match'](item, payload['params'])
            if type(decision) is not bool or type(reason) is not str or not 1 <= len(reason.strip()) <= MAX_REASON:
                raise ValueError('返回值须为布尔值和 1–400 字的理由')
            if not reason.isprintable():
                raise ValueError('理由须为可显示的单行文本')
            reason.encode()
            results.append((decision, reason.strip()))
        except (ValueError, TypeError, LookupError, ArithmeticError, AttributeError, UnboundLocalError) as exc:
            # Avoid leaking an observation's data through exception messages.
            message = str(exc) if type(exc) is ValueError else type(exc).__name__
            results.append((None, '过滤器数据求值失败：' + message[:160]))
    return {'results': results}


if __name__ == '__main__':
    try:
        result = _child_main()
    except (ValueError, OverflowError, RecursionError, MemoryError, OSError) as error:
        result = {'error': str(error)[:220] or '过滤器超过执行器资源限制'}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=True).encode('ascii'))
