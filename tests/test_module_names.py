"""Run: python3 tests/test_module_names.py"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from progress import module_label_name as name

assert name("9.65", "module:9.65", "9.65 Account Closure, Deletion & Data Rights") == "Account Closure, Deletion & Data Rights"
assert name("9.6", "module:9.6", "9.65 Other") == "9.65 Other"  # 9.6 must not eat the front of 9.65
assert name("9.60", "module:9.60", "module:9.60") == ""  # a description that only repeats the label names nothing
assert name("M03", "m03", "M03 \u2014 Users &amp; roles") == "Users & roles"
assert name("9.1", "module:9.1", "") == ""
assert name("M03", "m03", "m03 Users") == "Users"  # labels match case-insensitively
assert name("9.6", "module:9.6", "9.6. Name") == "Name"
assert name("9.6", "module:9.6", "9.6.1 Sub") == "9.6.1 Sub"
print("ok")
