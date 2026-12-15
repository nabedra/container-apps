"""The value corpus of PYEDGE-007 and the builders of the four sizes. Standard library only.

``VALUES`` is a list of (key, text, classes). Every text is distinct and contains no NUL (NUL is
tested apart). ``label_ok(text)`` is the API's rule for a label value (docs/api/v2.md section 1,
"Labels": 0-255 characters of UTF-8 without control characters), applied here from the document:
a control character is a code point of Unicode category Cc. Env values and command items take
every text of the corpus.
"""

from __future__ import annotations

import unicodedata

VALUES = [
    ("ascii", "plain-ascii 0123456789 ~", "ascii"),
    ("latin1", "caf\u00e9 \u00f1and\u00fa \u00c5str\u00f6m \u00df \u0153 \u00e6\u00f8", "non-ASCII letters"),
    ("cyrillic", "\u041f\u0440\u0438\u0432\u0435\u0442, \u043c\u0438\u0440! \u0401\u0451", "non-ASCII letters"),
    ("greek", "\u0395\u03bb\u03bb\u03b7\u03bd\u03b9\u03ba\u03ac \u03b1\u03b2\u03b3\u03b4 \u03a9\u03a8\u03a7", "non-ASCII letters"),
    ("cjk", "\u65e5\u672c\u8a9e\u306e\u30c6\u30ad\u30b9\u30c8 \u4e2d\u6587\u5b57 \ud55c\uad6d\uc5b4", "non-ASCII letters"),
    ("indic_thai", "\u0939\u093f\u0928\u094d\u0926\u0940 \u0e44\u0e17\u0e22 \u0ba4\u0bae\u0bbf\u0bb4\u0bcd", "non-ASCII letters"),
    ("arabic_rtl", "\u0645\u0631\u062d\u0628\u0627 \u0628\u0627\u0644\u0639\u0627\u0644\u0645 \u0661\u0662\u0663", "right-to-left"),
    ("hebrew_rtl", "\u05e9\u05dc\u05d5\u05dd \u05e2\u05d5\u05dc\u05dd", "right-to-left"),
    ("bidi_marks", "abc \u202e\u05d3\u05d2\u05db\u202c def \u200f\u200e end", "right-to-left, format characters"),
    ("emoji", "\U0001f642\U0001f600\U0001f680", "emoji"),
    ("emoji_zwj", "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466 \U0001f3f3\ufe0f\u200d\U0001f308",
     "emoji of several code points (ZWJ)"),
    ("emoji_skin", "\U0001f44d\U0001f3fd \U0001f44b\U0001f3ff", "emoji of several code points (modifier)"),
    ("emoji_flag", "\U0001f1ea\U0001f1f8 \U0001f1ef\U0001f1f5", "emoji of several code points (regional indicators)"),
    ("emoji_keycap", "1\ufe0f\u20e3 #\ufe0f\u20e3", "emoji of several code points (keycap)"),
    ("nfc_e", "caf\u00e9", "combining, NFC"),
    ("nfd_e", "cafe\u0301", "combining, NFD"),
    ("nfc_hangul", "\ud55c\uae00", "combining, NFC"),
    ("nfd_hangul", "\u1112\u1161\u11ab\u1100\u1173\u11af", "combining, NFD"),
    ("angstrom_forms", "\u00c5 \u212b A\u030a", "combining, three forms of one letter"),
    ("combining_stack", "a\u0300\u0301\u0302\u0303\u0304 Z\u0351\u035b\u0346", "combining, stacked marks"),
    ("dquote", 'say "hello" "" end', "quotes"),
    ("squote", "it's 'quoted' ''", "quotes"),
    ("mixed_quotes", "'\"`tick` '\"'", "quotes"),
    ("curly_quotes", "\u201csmart\u201d \u2018single\u2019 \u201elow\u201c \u00abguillemets\u00bb \u2039x\u203a", "quotes"),
    ("equals_inner", "a=b=c", "equals sign"),
    ("equals_only", "=", "equals sign"),
    ("equals_edges", "==x==", "equals sign"),
    ("dollar", "$HOME ${PATH} $(id) `id` $$ $1 \\$X", "dollar"),
    ("backslash_one", "\\", "backslash"),
    ("backslash_text", "C:\\Users\\n\\t\\x41 \\u00e9 \\\\ \\\"", "backslash"),
    ("tab", "a\tb\t\tc\t", "tab"),
    ("newline", "l1\nl2\r\nl3\rl4\n\n", "newline"),
    ("line_para_sep", "a\u2028b\u2029c", "U+2028 and U+2029"),
    ("nel_c1", "x\u0085y", "control character U+0085"),
    ("del", "x\x7fy", "control character U+007F"),
    ("c0_controls", "\x01\x1b[31mred\x1b[0m\x07\x08\x0b\x0c\x1f", "control characters (C0)"),
    ("edge_spaces", "  leading and trailing  ", "spaces"),
    ("one_space", " ", "spaces"),
    ("empty", "", "empty"),
    ("invisible", "a\u200bb\u200cc\u200dd\u2060e\ufeff \u00a0\u2003\u3000", "zero-width and no-break spaces"),
    ("supplementary", "\U00010000\U0001d54f\U0001f600\U0010ffff", "supplementary planes, highest code point"),
    ("noncharacters", "\ufffd\ufffe\uffff", "replacement character and noncharacters"),
    ("json_text", '{"a":[1,"\\u00e9"],"b":null} </script> \\u0000 \\/', "JSON-looking text"),
    ("shell_html", "%41%zz &amp; <b>x</b> ; | & > < * ? [a-z] ~ # !", "shell and HTML metacharacters"),
    ("everything", "caf\u00e9 \U0001f642 \"q\" a=b $X \\ \u05e9\u05dc\u05d5\u05dd e\u0301 \u2028 end", "mixed"),
]

assert len({text for _, text, _ in VALUES}) == len(VALUES) >= 30
assert len({key for key, _, _ in VALUES}) == len(VALUES)
assert all("\x00" not in text for _, text, _ in VALUES)


def has_control(text: str) -> bool:
    return any(unicodedata.category(char) == "Cc" for char in text)


def label_ok(text: str) -> bool:
    """The API's rule for a label value: at most 255 characters, no control character."""
    return len(text) <= 255 and not has_control(text)


def env_name(i: int) -> str:
    return f"V{i:02d}"


def label_key(i: int) -> str:
    return f"v{i:02d}"


def fit(nbytes: int) -> str:
    """Valid text of exactly ``nbytes`` UTF-8 bytes (far fewer characters): repeated mixed text
    with 1-, 2-, 3- and 4-byte characters, `=`, quotes, `$` and a backslash, ASCII filler, and
    a 4-byte character as the last character."""
    unit = "ab=\"$\\\u00e9\u65e5\U0001f642 "
    unit_size = len(unit.encode())
    body = nbytes - 4
    text = unit * (body // unit_size)
    text += "x" * (body - len(text.encode())) + "\U0001f642"
    assert len(text.encode()) == nbytes
    return text


def entry_bytes(name: str, value: str) -> int:
    """The size the record counts: name, separator `=`, value and the terminating NUL."""
    return len(name.encode()) + 1 + len(value.encode()) + 1


def value_for_entry(name: str, entry_size: int) -> str:
    value = fit(entry_size - len(name.encode()) - 2)
    assert entry_bytes(name, value) == entry_size
    return value


SIZES = (131071, 131072, 131073, 1048576)
LIMIT = 131072
