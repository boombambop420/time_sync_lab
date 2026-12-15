#!/usr/bin/env python3
"""Copy firmware and Raspberry Pi scripts into this repository without Wi-Fi credentials.

    python3 tools/import_firmware.py ~/esp/projects/time_sync_lab

The source project is only read. Nothing in this repository is replaced until every
check has passed; if one fails, the repository is left exactly as it was.

Order of work:
  1. Compare the project's 16 raw logs with data/SHA256SUMS. Any difference stops here.
  2. Build the cleaned copy in a temporary staging folder. Build output, sdkconfig and
     compiled images are left out because they can contain the password.
  3. Check the staged copy: the password is gone from every file, and the only lines
     that differ from the original are credential lines.
  4. Swap the staged folders into place.

The real values go to main/wifi_credentials.h, which git ignores, so the firmware
still builds on this computer. Passwords are never printed: in the change listing
they appear as ********. Use --ask to type a password the search did not recognize.
"""
import argparse
import difflib
import getpass
import hashlib
import re
import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SUBDIRS = ("main", "backups", "pi_scripts")
ROOT_FILES = ("CMakeLists.txt", "sdkconfig.defaults", "partitions.csv", "dependencies.lock")
SKIP_DIRS = {"build", ".git", "__pycache__", "managed_components", ".venv", "venv", ".vscode", ".idea"}
LOCAL_ONLY = {"wifi_credentials.h", "sdkconfig"}          # kept on this computer, ignored by git
SKIP_NAMES = LOCAL_ONLY | {"sdkconfig.old", ".DS_Store", ".env"}
SKIP_SUFFIX = {".bin", ".elf", ".map", ".o", ".a", ".pyc", ".zip", ".gz", ".tar"}
C_SUFFIX = {".c", ".h", ".cpp", ".hpp", ".cc", ".ino"}

STR = r'"((?:[^"\\\n]|\\.)*)"'
KEY = r"(?:ssid|pass(?:word|wd|phrase)?|pwd|psk)"
DEFINE = re.compile(rf"^([ \t]*)#[ \t]*define[ \t]+(\w*{KEY}\w*)[ \t]+{STR}([^\n]*)$", re.I | re.M)
ASSIGN = re.compile(rf"(\b\w*{KEY}\w*[ \t]*(?:\[[^\]]*\])?[ \t]*(?::[ \t]*\w+[ \t]*)?=[ \t]*(?:\([^)\n]*\)[ \t]*)?){STR}", re.I)
ASSIGN_SQ = re.compile(rf"(\b\w*{KEY}\w*[ \t]*=[ \t]*)'([^'\n]*)'", re.I)
COPY = re.compile(rf"(\bstr\w*cpy\s*\([^;\n]*?{KEY}[^;\n]*?,\s*){STR}", re.I)
CONFIG = re.compile(rf'^(CONFIG_\w*{KEY}\w*=){STR}$', re.I | re.M)
PLACEHOLDER = re.compile(r"^(CHANGE_ME|YOUR_|<|xxx|\*+$)", re.I)


def is_ssid(name):
    return "ssid" in name.lower()


def real(value, name="ssid"):
    """Is this a credential? WPA2 passwords have at least 8 characters, so shorter
    strings such as  pass_msg = "ok"  are left alone."""
    return bool(value) and not PLACEHOLDER.match(value) and (is_ssid(name) or len(value) >= 8)


def files_to_copy(src):
    for name in ROOT_FILES:
        if (src / name).is_file():
            yield src / name
    for sub in SUBDIRS:
        for p in sorted((src / sub).rglob("*")):
            rel = p.relative_to(src)
            if not p.is_file() or p.is_symlink() or SKIP_DIRS & set(rel.parts[:-1]):
                continue
            if p.name in SKIP_NAMES or p.name.startswith("sdkconfig.") and p.name != "sdkconfig.defaults" or p.suffix.lower() in SKIP_SUFFIX:
                print(f"  skipped  {rel}")
                continue
            yield p


def find_secrets(text):
    """[(kind, macro or None, value)] with kind 'ssid' or 'password'."""
    found = []
    for m in DEFINE.finditer(text):
        found.append(("ssid" if is_ssid(m[2]) else "password", m[2], m[3]))
    for rx in (ASSIGN, ASSIGN_SQ, COPY, CONFIG):
        for m in rx.finditer(text):
            found.append(("ssid" if is_ssid(m[1]) else "password", None, m[2]))
    return [f for f in found if real(f[2], f[0])]


def scrub(path, text, passwords):
    """Return cleaned text and the macros it now expects from wifi_credentials.h."""
    macros, original = {}, text
    is_c = bool(C_SUFFIX & {x.lower() for x in path.suffixes})      # also main.c.bak and the like

    def define(m):
        if not real(m[3], m[2]):
            return m[0]
        macros[m[2]] = m[3]
        return f'{m[1]}#ifndef {m[2]}\n{m[1]}#define {m[2]} "CHANGE_ME"{m[4]}\n{m[1]}#endif'

    def literal(m):
        if not real(m[2], m[1]):
            return m[0]
        if is_c:
            name = "TSL_WIFI_SSID" if is_ssid(m[1]) else "TSL_WIFI_PASSWORD"
            macros[name] = m[2]
            return m[1] + name
        return m[1] + '"CHANGE_ME"'

    if is_c:
        text = DEFINE.sub(define, text)
    text = CONFIG.sub(lambda m: m[1] + '"CHANGE_ME"' if real(m[2], m[1]) else m[0], text)
    for rx in (ASSIGN, ASSIGN_SQ, COPY):
        text = rx.sub(literal, text)
    for pw in sorted(passwords, key=len, reverse=True):      # comments, print strings, anything else
        text = text.replace(pw, "CHANGE_ME")
    if macros:
        head = ['#if __has_include("wifi_credentials.h")', '#include "wifi_credentials.h"   /* local file, ignored by git */', "#endif"]
        for name in ("TSL_WIFI_SSID", "TSL_WIFI_PASSWORD"):
            if name in macros:
                head += [f"#ifndef {name}", f'#define {name} "CHANGE_ME"', "#endif"]
        text = "\n".join(head) + "\n" + text
    return text, macros, text != original


def read(path):
    with open(path, encoding="utf-8", newline="") as fh:       # keep line endings as they are
        return fh.read()


def check_raw_data(src):
    problems = []
    for line in (REPO / "data/SHA256SUMS").read_text().splitlines():
        digest, name = line.split()
        for label, folder in (("this repository", REPO), ("your project", src)):
            f = folder / "data" / name
            if not f.is_file():
                problems.append(f"  {name}: missing from {label}")
            elif hashlib.sha256(f.read_bytes()).hexdigest() != digest:
                problems.append(f"  {name}: {label} has a different version from the one used in the report")
    if problems:
        sys.exit("FAILED: raw data does not match data/SHA256SUMS.\n" + "\n".join(problems) + "\nNothing was imported or changed.")
    print("Raw data: all 16 logs match data/SHA256SUMS, here and in your project.")


GUARD = re.compile(r'^\s*(#if __has_include\("wifi_credentials\.h"\)|#include "wifi_credentials\.h".*|#endif|#ifndef \w+|#define \w+ "CHANGE_ME".*)\s*$')


def changed_lines(rel, old, new, secrets):
    """Print a masked diff. Return any changed line that is not about credentials."""
    unexpected = []
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), n=0, lineterm=""):
        if line.startswith(("---", "+++", "@@")):
            continue
        body = line[1:]
        expected = any(v in body for v in secrets) if line[0] == "-" else (
            GUARD.match(body) or "CHANGE_ME" in body or "TSL_WIFI_" in body)
        if not expected:
            unexpected.append(f"{rel}: {line}")
        for v in sorted(secrets, key=len, reverse=True):
            line = line.replace(v, "********")
        print(f"      {line}")
    return unexpected


def fill_readme(text, staged):
    """Put the real Pi script names into the README commands when they are unambiguous."""
    notes = []
    scripts = [p for p in sorted((staged / "pi_scripts").rglob("*.py"))]
    tests = {"UDP_SERVER.py": lambda t: "5005" in t and "socket" in t,
             "PULSE_GENERATOR.py": lambda t: re.search(r"hardware_PWM|hardware_pwm", t)}
    for token, test in tests.items():
        hits = [p.relative_to(staged / "pi_scripts").as_posix() for p in scripts if test(read(p))]
        if f"pi_scripts/{token}" not in text:
            continue
        if len(hits) == 1:
            text = text.replace(f"pi_scripts/{token}", f"pi_scripts/{hits[0]}")
            notes.append(f"README: {token} is {hits[0]}")
        else:
            notes.append(f"README: replace {token} by hand, candidates: {hits or 'none found'}")
    return text, notes


def swap_in(staged, names):
    """Replace folders and files together, restoring the old ones if anything fails."""
    old = staged.parent / "previous"
    old.mkdir()
    moved, placed = [], []
    try:
        for name in names:
            target = REPO / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                (old / name).parent.mkdir(parents=True, exist_ok=True)
                target.rename(old / name)
                moved.append(name)
            (staged / name).rename(target)
            placed.append(name)
    except OSError as err:
        for name in placed:
            (REPO / name).rename(staged / name)
        for name in moved:
            (old / name).rename(REPO / name)
        sys.exit(f"FAILED while moving files ({err}). The repository was put back as it was.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("project", type=Path, help="local ESP-IDF project to copy from (read only)")
    ap.add_argument("--ask", action="store_true", help="also prompt for a password to remove")
    args = ap.parse_args()
    src = args.project.expanduser().resolve()
    if src == REPO:
        sys.exit("Run this from the new repository and point it at the original project, not at itself.")
    for sub in SUBDIRS:
        if not (src / sub).is_dir():
            sys.exit(f"Missing folder: {src / sub}")
    check_raw_data(src)

    # ---- read everything and collect the credentials
    sources = list(files_to_copy(src))
    texts, passwords, ssids = {}, set(), set()
    local_files = [f for f in (src / "main/wifi_credentials.h", src / "sdkconfig") if f.is_file()]
    for p in sources + local_files:
        try:
            texts[p] = read(p)
        except UnicodeDecodeError:
            sys.exit(f"{p.relative_to(src)} is not a text file, so it cannot be checked for credentials. Nothing was changed.")
        for kind, _, value in find_secrets(texts[p]):
            (ssids if kind == "ssid" else passwords).add(value)
    if args.ask:
        typed = getpass.getpass("Wi-Fi password to remove (not shown): ")
        if typed:
            passwords.add(typed)
    if not passwords:
        sys.exit("No hard-coded password was recognized. Nothing was changed. Rerun with --ask and type it.")

    # ---- build and check the staged copy
    with tempfile.TemporaryDirectory(prefix=".import_", dir=REPO) as tmp:
        staged = Path(tmp) / "new"
        listing, macros_needed, unexpected = [], {}, []
        for sub in SUBDIRS:
            (staged / sub).mkdir(parents=True)
        print("\nChanges made while copying (passwords and SSIDs masked):")
        for p in sources:
            rel = p.relative_to(src)
            text, macros, changed = scrub(p, texts[p], passwords)
            out = staged / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            with open(out, "w", encoding="utf-8", newline="") as fh:
                fh.write(text)
            for k, v in macros.items():                        # main/ wins; backups may use other names
                if rel.parts[0] == "main" or k not in macros_needed:
                    macros_needed[k] = v
            print(f"  {'cleaned  ' if changed else 'identical'} {rel}")
            if changed:
                unexpected += changed_lines(rel, texts[p], text, passwords | ssids)
            elif out.read_bytes() != p.read_bytes():
                unexpected.append(f"{rel}: copy differs from the original")
            listing.append((rel.as_posix(), hashlib.sha256(out.read_bytes()).hexdigest()[:16],
                            "credentials removed" if changed else "unchanged"))
        if unexpected:
            print("\nUnexpected changes:")
            for u in unexpected:
                for v in passwords:
                    u = u.replace(v, "********")
                print("  " + u)
            sys.exit("FAILED: cleaning changed lines that are not credentials. Nothing in the repository was changed.")

        (staged / "docs").mkdir()
        (staged / "docs/source_files.md").write_text(
            "# Imported source files\n\nCopied by tools/import_firmware.py. Hashes are of the files in this repository.\n\n"
            "| File | SHA-256 (first 16) | Change |\n|---|---|---|\n"
            + "".join(f"| {a} | `{b}` | {c} |\n" for a, b, c in listing), encoding="utf-8")
        readme, notes = fill_readme(read(REPO / "README.md"), staged)
        (staged / "README.md").write_text(readme, encoding="utf-8")
        if macros_needed:
            (staged / "main/wifi_credentials.example.h").write_text(
                "/* Copy to wifi_credentials.h and fill in. That file is ignored by git. */\n#pragma once\n"
                + "".join(f'#define {k} "CHANGE_ME"\n' for k in sorted(macros_needed)), encoding="utf-8")

        leaks = []
        for base in (staged, REPO):
            for f in base.rglob("*"):
                rel = f.relative_to(base)
                if not f.is_file() or rel.parts[0] == ".git" or f.name in LOCAL_ONLY or rel.parts[0].startswith(".import_"):
                    continue
                if "build" in rel.parts or rel.parts[0] in SUBDIRS and base is REPO:
                    continue                                   # ignored by git, or about to be replaced
                if any(v.encode() in f.read_bytes() for v in passwords):
                    leaks.append(rel.as_posix())
        if leaks:
            sys.exit("FAILED: the password is still present in " + ", ".join(sorted(set(leaks))) + ". Nothing was changed.")

        # files that stay on this computer, added after the password search
        if (src / "main/wifi_credentials.h").is_file():
            shutil.copyfile(src / "main/wifi_credentials.h", staged / "main/wifi_credentials.h")
            if macros_needed:
                sys.exit("FAILED: main/ has both a wifi_credentials.h and hard-coded credentials. Nothing was changed.")
        elif macros_needed:
            (staged / "main/wifi_credentials.h").write_text(
                "#pragma once\n" + "".join(f'#define {k} "{v}"\n' for k, v in sorted(macros_needed.items())), encoding="utf-8")
        if (src / "sdkconfig").is_file():
            shutil.copyfile(src / "sdkconfig", staged / "sdkconfig")

        names = list(SUBDIRS) + ["docs/source_files.md", "README.md"] + [
            n for n in ROOT_FILES + ("sdkconfig",) if (staged / n).is_file()]
        swap_in(staged, names)

    print(f"\n{len(listing)} files imported. The password was not found in any file that git will track.")
    for n in notes:
        print(n)


if __name__ == "__main__":
    main()
