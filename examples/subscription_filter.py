def match(observation, params):
    """用订阅参数 terms 指定要寻找的出口政策词。"""
    title = observation.get("title", "").casefold()
    for term in params.get("terms", ["出口许可", "export licensing"]):
        if term and term.casefold() in title:
            return True, "标题含政策词 " + term
    return False, "标题未提及所选政策词"
