"""Stateful interpreter with a separate result descriptor for the guest agent."""

import ast
import base64
import io
import json
import os
import sys
import traceback

requests = sys.stdin.buffer
sys.stdin = open(os.devnull)
responses = os.fdopen(3, "wb", buffering=0)
scope = {"__name__": "__main__"}


def default(value):
    # Pandas and NumPy scalar results retain their JSON type.
    if hasattr(value, "item"):
        try:
            scalar = value.item()
            if isinstance(scalar, (str, bool, int, float)):
                return scalar
        except (ValueError, TypeError):
            pass
    return repr(value)


def evaluate(source):
    tree = ast.parse(source, filename="<sandbox>")
    expr = tree.body.pop() if tree.body and isinstance(tree.body[-1], ast.Expr) else None
    exec(compile(tree, "<sandbox>", "exec"), scope)
    if expr is not None:
        return eval(compile(ast.Expression(expr.value), "<sandbox>", "eval"), scope)


def charts():
    plt = sys.modules.get("matplotlib.pyplot")
    if plt is None:
        return []
    images = []
    for number in plt.get_fignums():
        figure = plt.figure(number)
        with io.BytesIO() as data:
            figure.savefig(data, format="png")
            images.append(base64.b64encode(data.getbuffer()).decode("ascii"))
        plt.close(figure)
    return images


for line in requests:
    try:
        status = b"0"
        value = evaluate(json.loads(line))
        result = json.dumps(
            dict(value=value, images=charts(), error=None), default=default, allow_nan=False
        )
        if len(result) > 16 * 1024 * 1024:
            raise ValueError("Python result exceeds 16 MiB")
    except BaseException:
        status = b"1"
        result = json.dumps(dict(value=None, images=[], error=traceback.format_exc()[-1000000:]))
    sys.stdout.flush()
    sys.stderr.flush()
    responses.write(status + result.encode("ascii") + b"\n")
