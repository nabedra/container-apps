"""Copy stdin to stdout without keys, tokens, signed URLs or account numbers. Runs on the test machine."""
import re
import sys

NAMES = (r"token|secret|password|passwd|api[_-]?key|access[_-]?key|private[_-]?key|authorization|cookie|"
         r"credentials?|signature|session[_-]?(?:url|id|key|token)")
RULES = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", "[redacted private key]", re.S),
    (r"nca_v1\.[\w.=-]+", "nca_v1.[redacted]", 0),
    (r"\b(nca_tok_|ncaj_|ghp_|gho_|ghs_|github_pat_|sk-|xox[a-z]-)[\w-]{6,}", r"\1[redacted]", 0),
    (r"\beyJ[\w-]+\.[\w-]+(?:\.[\w-]+)?", "[redacted JWT]", 0),
    (r"\b(?:AKIA|ASIA|AROA|AIDA)[A-Z0-9]{12,}", "[redacted AWS id]", 0),
    (r"\b(arn:aws[\w-]*:[\w-]*:[\w-]*:)\d{12}\b", r"\1[account]", 0),
    (r"s3://[^\s/\"']+", "s3://[bucket]", 0),
    (r"(\w+://)[^\s/@:]+:[^\s/@]+@", r"\1[redacted]@", 0),
    (r"([?&#](?:X-Amz-[\w-]+|" + NAMES + r"|key|sig|auth|code|ticket|session|t|k)=)[^&\s\"'<>]+", r"\1[redacted]", re.I),
    (r"\b(Bearer|Basic)\s+[\w.~+/=-]{8,}", r"\1 [redacted]", re.I),
    (r"(?<![\w-])((?:[\w-]*[_-])?(?:" + NAMES + r")[\"']?\s*[:=]\s*[\"']?)(?!\[redacted|Bearer|Basic)[^\s\"',;}\]]{8,}",
     r"\1[redacted]", re.I),
]
RULES = [(re.compile(pattern, flags), new) for pattern, new, flags in RULES]
# What looks random and has no name: capitals, small letters and digits in one long word. Hex digests stay.
WORD = re.compile(r"[\w+-]{24,}=*")


def random_word(match):
    word = match[0]
    mixed = re.search("[A-Z]", word) and re.search("[a-z]", word) and len(re.findall(r"\d", word)) > 1
    return "[redacted value]" if mixed else word


def clean(text):
    for pattern, new in RULES:
        text = pattern.sub(new, text)
    return WORD.sub(random_word, text)


if __name__ == "__main__":
    sys.stdout.write(clean(sys.stdin.buffer.read().decode("utf-8", "replace")))
