import re

NAME = r"(?:(?:password|passwd|passphrase|pwd|secret|token|credential|(?:api|account|access|shared|subscription|functions)[-_]?key|keymaterial|connectionstring|securestring)\w{0,40}|\$\w{0,40}(?:pw|pass)\b)"
BEFORE_VALUE = r"(?:(?:-\w{1,30}|\[[\w.]{1,60}\]|[@$]?\()\s{0,20}){0,4}"
QUOTED = r"""(["'])(?:`.|(?!\2)[^`\n])+\2"""
MORE_QUOTED = r"""(?:\s{0,5}\+\s{0,5}(?:"[^"\n]*"|'[^'\n]*'|\$\w+))*"""
SHOWN = r"\1(hidden)"
HIDDEN = r"\1\2(hidden)\2"
SCRIPT_SECRETS = [(re.compile(pattern, re.IGNORECASE), shown) for pattern, shown in [
    (r"(?-i:(-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----)[^-]+)", SHOWN),
    (r"(?-i:(?<![\w-])eyJ[\w-]{10,4000}\.[\w-]{10,4000}\.[\w-]*)", "(hidden)"),
    (rf"(\b(?:key|name)=[\"']{NAME}[\"']\s{{1,10}}value=[\"'])[^\"'\n]+", SHOWN),
    (r"([\"'])[^\"'\n]{1,500}\1(?=\s{0,20}\|\s{0,20}ConvertTo-SecureString)", r"\1(hidden)\1"),
    (rf"""({NAME}\s{{0,20}}\+?=\s{{0,20}})@(["'])\r?\n(?s:.){{0,5000}}?\n\2@""", HIDDEN),
    (rf"({NAME}\s{{0,20}}=\s{{0,20}}@\()[^)]{{1,2000}}(?=\))", SHOWN),
    (rf"""({NAME}["']?\s{{0,20}}(?:\+?[:=]\s{{0,20}})?{BEFORE_VALUE}){QUOTED}{MORE_QUOTED}""", HIDDEN),
    (r"""(\$(?!reg)\w{0,40}key\s{0,20}=\s{0,20}\(?)(["'])[^"'\\\s]{8,}\2""", HIDDEN),
    (rf"(pscredential[^\n,]{{0,200}},\s{{0,20}}){QUOTED}", HIDDEN),
    (rf"({NAME}(?:=|:[ \t]{{1,3}}))[^\s\"'$;,(){{}}]{{3,}}", SHOWN),
    (rf"(-\w{{0,20}}{NAME}[ \t:]{{1,5}})[^\s\"'$(@{{\[|;-][^\s;|)]{{2,}}", SHOWN),
    (rf"(<(\w{{0,30}}{NAME})(?:\s[^<>]{{0,200}})?>)[^<]+(?=</\2>)", SHOWN),
    (r"(\bBearer\s{1,5}|\bBasic\s{1,5}(?=[\w+/=]{16}))[\w.~+/=@!-]{8,}", SHOWN),
    (r"(\bnet1?(?:\.exe)?[ \t]{1,20}user[ \t]{1,20}(?:\"[^\"\n]{1,100}\"|[^\s/\"]{1,100})[ \t]{1,20})[^\s/*]\S*", SHOWN),
    (r"([?&](?:sig|code|key)=)[^\s\"'&]{3,}", SHOWN),
    (r"(\bcurl(?:\.exe)?\b[^\n]{0,500}?\s(?:-u|--user)[\s=]{1,5}[\"']?[^\s:\"']{1,100}:)[^\s\"']+", SHOWN),
    (r"(\s/(?:rp|pw|pwd|pass|password)(?:[ \t]{1,5}|:))[^\s/]\S*", SHOWN),
    (r"(\bpsexec(?:64)?(?:\.exe)?\b[^\n]{0,300}?\s-p\s{1,5})\S+", SHOWN),
    (r"(\bnet1?(?:\.exe)?[ \t]{1,20}use\b[^\n]{0,100}?\\\\[^\s]{1,200}[ \t]{1,20})[^\s/*]\S*", SHOWN),
    (r"(/v[ \t]{1,5}\"?\w{0,40}(?:password|pwd|secret|key)\w{0,40}\"?[ \t][^\n]{0,60}?/d[ \t]{1,5})(?:\"[^\"\n]*\"|\S+)", SHOWN),
    (r"(://[^\s:/@\"']{1,100}:)[^\s@/\"']{1,200}(?=@)", SHOWN),
    (r"(?<!\d)\d{6}(?:-\d{6}){7}(?!\d)", "(hidden)"),
]]


def hide_script_secrets(script: str) -> str:
    for pattern, shown in SCRIPT_SECRETS:
        script = pattern.sub(shown, script)
    return script


def hide_in_columns(row: dict) -> dict:
    return {
        name: hide_script_secrets(value) if isinstance(value, str) and re.search("output|error", name, re.IGNORECASE) else value
        for name, value in row.items()
    }
