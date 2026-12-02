#!/usr/bin/env python3
"""Refuse a checkpoint whose pickle imports anything beyond plain data and tensors."""
import pickletools, sys, zipfile
ALLOWED = ("__builtin__.", "builtins.", "collections.OrderedDict", "collections.defaultdict",
           "omegaconf.", "torch.FloatStorage", "torch.HalfStorage", "torch._utils._rebuild_tensor_v2",
           "typing.Any")
BLOCKED = ("eval", "exec", "compile", "getattr", "open", "__import__", "apply")
bad = []
for path in sys.argv[1:]:
    z = zipfile.ZipFile(path)
    data = z.read(next(n for n in z.namelist() if n.endswith("data.pkl")))
    strs, found = [], set()
    for op, arg, _ in pickletools.genops(data):
        if op.name == "GLOBAL":
            found.add(arg.replace(" ", "."))
        elif op.name in ("SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8"):
            strs.append(arg)
        elif op.name == "STACK_GLOBAL":
            found.add(f"{strs[-2]}.{strs[-1]}")
    for g in sorted(found):
        if not g.startswith(ALLOWED) or g.rsplit(".", 1)[-1] in BLOCKED:
            bad.append(g)
if bad:
    sys.exit(f"UNSAFE imports in checkpoint: {bad}")
print("checkpoint audit: clean")
