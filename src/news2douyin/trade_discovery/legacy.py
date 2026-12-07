"""The title-level trade channels shared with the original weekly edition."""
import re


CHANNELS = (
    ('贸易政策', r'出口管制|进出口禁令|关税|反倾销|出口禁令|限制出口|tariffs?|anti.?dumping|export (?:controls?|ban|policy|restriction)|prohibit.{0,16}export|export.{0,40}prohibit'),
    ('物流', r'港口.{0,10}(?:关闭|罢工|封锁)|航道.{0,8}中断|port.{0,20}(?:closure|strike|blockade)|shipping disruption'),
    ('供应与需求', r'停产|供应中断|进口配额|采购禁令|supply disruption|production halt|import quota|procurement ban'),
)
RULES = [(label, re.compile(expr, re.I)) for label, expr in CHANNELS]
CHINA = re.compile(r'中国|中方|对华|输华|\bchin(?:a|ese)\b', re.I)


def label_for(title):
    return next((name for name, expr in RULES if expr.search(title or '')), '')


def is_indirect(title, excerpt):
    return not bool(CHINA.search((title or '')+' '+(excerpt or '')))
