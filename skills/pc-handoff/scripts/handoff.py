#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pc-handoff 도구: 대화와 관련 파일을 한 폴더(묶음)에 모아 PC 사이를 오가게 함.

쓰는 법 (표준 라이브러리만 씀, Python 3.8 이상):

    python handoff.py init     <묶음> --name "작업 이름" [--alias PC이름] [--inplace]
    python handoff.py pc       <묶음> [--alias 별명] [--note "메모"]
    python handoff.py sessions [--cwd 작업폴더] [--days 14]
    python handoff.py touched  <세션> [<세션> ...] [--root 작업폴더] [--out 목록.txt] [--with-read]
    python handoff.py export   <묶음> <세션> [<세션> ...] [--with-results]
    python handoff.py collect  <묶음> --root 작업폴더 [--from-list 목록.txt] [경로 ...]
    python handoff.py status   <묶음>
    python handoff.py return   <묶음> [--root 작업폴더] [--apply]
    python handoff.py check    <묶음>
    python handoff.py zip      <묶음> [--out 파일.zip]

<세션> 은 세션 ID(앞 8자만 써도 됨)나 .jsonl 파일 경로.
이 도구는 원본을 지우지 않음. 덮어쓰기가 생기는 것은 `return --apply` 뿐이고,
그때도 덮어쓰기 전의 파일을 `_이어받기/되돌리기/<시각>/` 에 먼저 복사해 둠.
"""
import argparse
import datetime as dt
import fnmatch
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import sys
import zipfile

# Windows 콘솔(cp949)에서 한글·기호가 깨지거나 오류가 나지 않게 함
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

TOOL_VERSION = 3            # 도구를 고치면 올림. 묶음 안 사본이 옛 판이면 새 판으로 바꿔 줌
META = "_이어받기"          # 묶음 안에서 기록·도구를 두는 폴더
WORK = "작업물"             # 모아 온 관련 파일을 두는 폴더
HANDOFF = "00_이어받기.md"  # 지금 상태 한 장
OUTSIDE = "_밖"             # 작업 폴더 밖에서 가져온 파일을 두는 곳 (작업물/_밖/...)
MANIFEST = "파일목록.json"
PCS = "pcs.json"

# 폴더를 통째로 모을 때 건너뛰는 것 (임시·캐시·잠금 파일)
SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".ipynb_checkpoints",
             ".mypy_cache", ".pytest_cache", "_trash", META}
SKIP_FILES = ["~$*", "*.tmp", "*.lock", "Thumbs.db", ".DS_Store", "desktop.ini", "*.pyc"]
TEXT_EXT = {".md", ".txt", ".csv", ".json", ".py", ".ps1", ".m", ".bat", ".yaml", ".yml",
            ".tex", ".bib", ".ini", ".cfg", ".log", ".js", ".html", ".css"}
# 대화 기록에 섞여 들어가면 곤란한 것 (찾으면 알려 주기만 함)
SECRET_PATTERNS = [
    ("Anthropic 키", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("GitHub 토큰", re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}")),
    ("AWS 키", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("OpenAI 형식 키", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("개인 키 블록", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("비밀번호로 보이는 줄", re.compile(r"(?i)\b(password|passwd|비밀번호|secret|api[_-]?key|token)\b\s*[:=]\s*['\"]?[^\s'\"]{6,}")),
]


# ---------------------------------------------------------------- 공통 함수
def now():
    return dt.datetime.now().astimezone()


def stamp(t=None):
    return (t or now()).strftime("%Y-%m-%d %H:%M")


def die(msg):
    print("오류: " + msg, file=sys.stderr)
    sys.exit(2)


def norm(p):
    """경로 비교용: 절대 경로로 만들고 구분자를 통일함."""
    return os.path.normcase(os.path.normpath(os.path.abspath(os.path.expanduser(p))))


def is_under(path, root):
    path, root = norm(path), norm(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def read_json(path, default):
    if not os.path.isfile(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_text(path, text):
    """글 파일은 항상 UTF-8 로 씀 (PowerShell 문자열로 쓰다 NUL 바이트가 섞인 일이 있었음)."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def write_json(path, data):
    write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def meta_dir(bundle):
    return os.path.join(bundle, META)


def need_bundle(bundle):
    bundle = os.path.abspath(os.path.expanduser(bundle))
    if not os.path.isfile(os.path.join(meta_dir(bundle), MANIFEST)):
        die(f"묶음이 아님: {bundle}\n   ({META}/{MANIFEST} 이 없음. 처음이면 init 부터 함)")
    refresh_tool(bundle)
    return bundle


def refresh_tool(bundle):
    """묶음 안의 도구 사본이 지금 돌고 있는 도구보다 옛 판이면 새 판으로 바꿈."""
    me = os.path.abspath(__file__)
    copy = os.path.join(meta_dir(bundle), "도구", "handoff.py")
    if norm(me) == norm(copy):
        return
    old = -1
    try:
        if os.path.isfile(copy):
            with open(copy, encoding="utf-8", errors="replace") as f:
                m = re.search(r"^TOOL_VERSION\s*=\s*(\d+)", f.read(), re.M)
            old = int(m.group(1)) if m else 0
        if old < TOOL_VERSION:
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            shutil.copy2(me, copy)
            print(f"알림: 묶음 안 도구 사본을 새 판({TOOL_VERSION})으로 바꿈")
        elif old > TOOL_VERSION:
            print(f"알림: 묶음 안 도구 사본이 더 새 판임({old} > {TOOL_VERSION}). 묶음 안의 {META}/도구/handoff.py 를 쓰는 것이 좋음")
    except OSError:
        pass


def load_manifest(bundle):
    return read_json(os.path.join(meta_dir(bundle), MANIFEST), None)


def save_manifest(bundle, man):
    write_json(os.path.join(meta_dir(bundle), MANIFEST), man)
    render_file_list(bundle, man)


def host():
    # HANDOFF_HOST 는 시험할 때 다른 PC 인 척하기 위한 것 (평소에는 쓰지 않음)
    return os.environ.get("HANDOFF_HOST") or socket.gethostname() or platform.node() or "PC"


def pc_id(bundle):
    """이 PC 를 부르는 이름: 등록한 별명이 있으면 별명, 없으면 컴퓨터 이름."""
    env = os.environ.get("HANDOFF_PC")
    if env:
        return env
    pcs = read_json(os.path.join(meta_dir(bundle), PCS), {})
    return pcs.get(host(), {}).get("alias") or host()


def safe_name(s):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", s).strip("_") or "PC"


def skip_file(name):
    return any(fnmatch.fnmatch(name, pat) for pat in SKIP_FILES)


# ---------------------------------------------------------------- 묶음 만들기
CLAUDE_MD = """# 이 폴더는 PC 사이를 오가는 작업 묶음임 (pc-handoff)

작업 이름: {name}

이 폴더를 연 Claude 는 아래 순서로 함. `pc-handoff` 스킬이 있으면 그 지침이 더 자세함.

1. `00_이어받기.md` 를 먼저 읽음. 이어서 `_이어받기/대화기록/` 의 가장 최근 날짜 파일을 읽음.
   더 자세한 맥락이 필요할 때만 `_이어받기/대화전문/` 을 찾아 읽음.
2. 이 PC 에서 처음이면 사용자가 이 PC 를 부르는 이름을 물어
   `python _이어받기/도구/handoff.py pc . --alias <이름>` 으로 등록함.
3. `00_이어받기.md` 의 "다음에 할 일"과 "이 PC 에서 먼저 확인할 것"부터 시작함.
4. 답을 마칠 때마다 `_이어받기/대화기록/YYYY-MM-DD.md` 에 한 토막을 덧붙임 (형식은 그 폴더의 README).
5. 멈추기 전에: `python _이어받기/도구/handoff.py export . <세션>` 으로 대화 원본을 넣고,
   `00_이어받기.md` 를 통째로 새로 쓰고, 대화기록 토막을 덧붙인 뒤 `status .` 와 `check .` 를 돌림.
6. 사용자가 따로 시키지 않으면 이 폴더 밖에는 쓰지 않음. 지우기·덮어쓰기는 먼저 물음.
7. 글 파일은 파일 쓰기 도구나 Python 으로 씀. PowerShell 문자열·echo 로 한글 파일을 쓰지 않음.
"""

HANDOFF_MD = """# 이어받기 — 지금 상태 한 장

> 일을 멈출 때마다 이 파일을 **통째로 새로 씀**. 다음에 이 폴더를 여는 사람(또는 Claude)이
> 이것만 읽고 이어갈 수 있어야 함. 지난 판은 지우지 말고 맨 아래 "지난 이어받기"로 내림.

작업 이름: {name}

## 마지막 갱신
- 언제: {when}
- 어디서: {pc}
- 누가: (채울 것: 어느 대화인지 알 수 있게 첫 지시 한 줄)

## 지금 상태 한 줄
(채울 것)

## 끝난 것 (이번에 한 일)
- (채울 것: 만든·고친 파일과 얻은 값)

## 걸어 둔 것
- (채울 것: 돌아가는 계산·기다리는 것. 없으면 "없음")

## 다음에 할 일
1. (채울 것: 바로 실행할 수 있게 구체적으로)

## 다음 PC 에서 먼저 확인할 것
- (채울 것: 이 PC 에서 만들었지만 돌려 보지 못한 도구, 필요한 프로그램·판본, 경로가 달라지는 곳)

## 다음 PC 에서 알아야 할 것
- (채울 것: 겪은 함정, 문서와 실제가 달랐던 점)

## 사용자가 정한 것
- (채울 것: 날짜와 함께, 사용자가 한 말에 가깝게)

## 사용자가 정할 것 (아직 답 없음)
- (채울 것. 없으면 "없음")

## 파일이 있는 곳
- (채울 것: 이 묶음 안의 주요 파일, 묶음에 넣지 못한 큰 파일·프로그램의 위치)

---

## 지난 이어받기
(아직 없음)
"""

LOG_README = """# 대화기록

사용자와 Claude 가 주고받은 내용을 날짜별 파일(`YYYY-MM-DD.md`)로 이어 적는 곳.
답을 마칠 때마다 바로 덧붙임. 지우거나 고쳐 쓰지 않음(틀린 것은 새 토막으로 바로잡음).
어느 PC 에서 하든 같은 방식으로 이어 적으면 양쪽 맥락이 한 줄로 이어짐.

```
## HH:MM · <PC 이름>
- 사용자: (사용자가 한 말을 원문 그대로. 자동 진행이면 "(없음, 자동 진행)")
- 한 일: (만든·고친 파일, 실행한 것, 얻은 값)
- 정한 것: (사용자가 정했거나 Claude 가 정한 것과 그 이유. 없으면 "없음")
- 다음: (바로 다음에 할 일)
```

대화 전체(도구 호출 포함)는 `../대화전문/`, 원본(jsonl)은 `../raw_jsonl/<PC>/` 에 있음.
"""


def cmd_init(a):
    bundle = os.path.abspath(os.path.expanduser(a.bundle))
    md = meta_dir(bundle)
    if os.path.isfile(os.path.join(md, MANIFEST)):
        die(f"이미 묶음임: {bundle} (갱신은 pc / export / collect 를 씀)")
    if os.path.isdir(bundle) and os.listdir(bundle) and not a.inplace:
        die(f"폴더가 비어 있지 않음: {bundle}\n   지금 작업 폴더를 그대로 묶음으로 쓰려면 --inplace 를 붙임")
    for d in ("대화기록", "대화전문", "raw_jsonl", "도구"):
        os.makedirs(os.path.join(md, d), exist_ok=True)
    if not a.inplace:
        os.makedirs(os.path.join(bundle, WORK), exist_ok=True)
    man = {"version": 1, "name": a.name, "mode": "inplace" if a.inplace else "collect",
           "created": stamp(), "roots": {}, "files": {}, "skipped": []}
    pcs = {}
    if a.alias:
        pcs[host()] = {"alias": a.alias, "first_seen": stamp()}
    write_json(os.path.join(md, PCS), pcs)
    write_text(os.path.join(md, "대화기록", "README.md"), LOG_README)
    # 도구 사본: 스킬이 없는 PC 에서도 쓸 수 있게
    shutil.copy2(os.path.abspath(__file__), os.path.join(md, "도구", "handoff.py"))
    hp = os.path.join(bundle, HANDOFF)
    if not os.path.exists(hp):
        write_text(hp, HANDOFF_MD.format(name=a.name, when=stamp(), pc=a.alias or host()))
    else:
        print(f"알림: {HANDOFF} 가 이미 있어 그대로 둠")
    cp = os.path.join(bundle, "CLAUDE.md")
    if not os.path.exists(cp):
        write_text(cp, CLAUDE_MD.format(name=a.name))
    else:
        add = os.path.join(md, "CLAUDE_추가할_내용.md")
        write_text(add, CLAUDE_MD.format(name=a.name))
        print(f"알림: CLAUDE.md 가 이미 있어 건드리지 않음. 넣을 내용은 {add} 에 둠 (사용자에게 묻고 덧붙일 것)")
    save_manifest(bundle, man)
    print(f"묶음을 만듦: {bundle}  (방식: {'제자리' if a.inplace else '모으기'})")
    a.note = None
    cmd_pc(a)   # 이 PC 를 바로 등록함
    print("다음: export 로 대화 넣기" + ("" if a.inplace else " → collect 로 파일 모으기"))


def cmd_pc(a):
    bundle = need_bundle(a.bundle)
    path = os.path.join(meta_dir(bundle), PCS)
    pcs = read_json(path, {})
    h = host()
    me = pcs.get(h, {"first_seen": stamp()})
    if a.alias:
        me["alias"] = a.alias
    if a.note:
        me["note"] = a.note
    me.update({"os": f"{platform.system()} {platform.release()}", "home": os.path.expanduser("~"),
               "bundle_path": bundle, "python": platform.python_version(), "last_seen": stamp()})
    pcs[h] = me
    write_json(path, pcs)
    lines = ["# PC 목록", "", "이 묶음을 연 적이 있는 PC. `handoff.py pc` 가 고쳐 씀.", "",
             "| 부르는 이름 | 컴퓨터 이름 | OS | 홈 폴더 | 이 PC 에서 묶음 위치 | Python | 처음 | 마지막 | 메모 |",
             "|---|---|---|---|---|---|---|---|---|"]
    for name, p in pcs.items():
        lines.append("| {} | {} | {} | `{}` | `{}` | {} | {} | {} | {} |".format(
            p.get("alias", "(없음)"), name, p.get("os", ""), p.get("home", ""), p.get("bundle_path", ""),
            p.get("python", ""), p.get("first_seen", ""), p.get("last_seen", ""), p.get("note", "")))
    write_text(os.path.join(meta_dir(bundle), "PC목록.md"), "\n".join(lines) + "\n")
    print(f"이 PC: {me.get('alias') or h} (컴퓨터 이름 {h}). 등록된 PC {len(pcs)}대.")
    if not me.get("alias"):
        print("알림: 별명이 없음. 사용자가 부르는 이름(예: 연구실PC, 시뮬컴)을 --alias 로 붙이면 기록이 읽기 쉬움")


# ---------------------------------------------------------------- Claude Code 대화 찾기
def projects_dir():
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "projects")


def iter_records(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except Exception:
                continue


def clean_user_text(text):
    """사용자 말에서 프로그램이 끼워 넣은 꼬리표를 뺌."""
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "", text, flags=re.S)
    text = re.sub(r"<(local-command-stdout|local-command-caveat|command-message|command-args)>.*?</\1>", "", text, flags=re.S)
    return text.strip()


def user_text(rec):
    """사용자 기록에서 사람이 쓴 글만 꺼냄 (도구 결과는 뺌)."""
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isSidechain"):
        return ""
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, str):
        return clean_user_text(content)
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text", ""))
    return clean_user_text("\n".join(parts))


def local_time(ts):
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except Exception:
        return None


def session_info(path, deep=False):
    info = {"path": path, "id": os.path.splitext(os.path.basename(path))[0], "cwd": "", "first": "",
            "start": None, "end": None, "users": 0, "size": os.path.getsize(path)}
    for i, rec in enumerate(iter_records(path)):
        t = local_time(rec.get("timestamp", "")) if rec.get("timestamp") else None
        if t:
            info["start"] = info["start"] or t
            info["end"] = t
        if not info["cwd"] and rec.get("cwd"):
            info["cwd"] = rec["cwd"]
        txt = user_text(rec)
        if txt:
            info["users"] += 1
            if not info["first"]:
                info["first"] = " ".join(txt.split())[:70]
        if not deep and i > 400 and info["cwd"] and info["first"]:
            break  # 목록만 볼 때는 앞부분만 읽음
    if not deep:
        info["end"] = last_time(path) or info["end"]
    return info


def last_time(path):
    """파일 끝부분만 읽어 마지막 기록의 시각을 찾음 (큰 파일을 다 읽지 않으려고)."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - 262144))
        tail = f.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(tail):
        try:
            t = local_time(json.loads(line).get("timestamp") or "")
        except Exception:
            continue
        if t:
            return t
    return None


def all_sessions():
    root = projects_dir()
    out = []
    if not os.path.isdir(root):
        return out
    for d in os.listdir(root):
        dp = os.path.join(root, d)
        if not os.path.isdir(dp):
            continue
        for f in os.listdir(dp):
            if f.endswith(".jsonl"):
                out.append(os.path.join(dp, f))
    return out


def find_session(arg):
    if os.path.isfile(arg):
        return os.path.abspath(arg)
    hits = [p for p in all_sessions() if os.path.basename(p).startswith(arg)]
    if not hits:
        die(f"세션을 찾지 못함: {arg}\n   (찾은 곳: {projects_dir()}. sessions 명령으로 목록을 봄)")
    if len(hits) > 1:
        die(f"'{arg}' 로 시작하는 세션이 {len(hits)}개임. 더 길게 적을 것:\n   " + "\n   ".join(hits))
    return hits[0]


def cmd_sessions(a):
    paths = all_sessions()
    if not paths:
        print(f"이 PC 에서 Claude Code 대화 기록을 찾지 못함 ({projects_dir()}).")
        print("claude.ai 채팅·Cowork 대화는 이 자리에 없음 → 대화기록은 Claude 가 지금 대화에서 직접 적음.")
        return
    limit = now() - dt.timedelta(days=a.days)
    rows = []
    for p in paths:
        if not a.all and dt.datetime.fromtimestamp(os.path.getmtime(p)).astimezone() < limit:
            continue
        info = session_info(p)
        if a.cwd and info["cwd"] and not (is_under(info["cwd"], a.cwd) or is_under(a.cwd, info["cwd"])):
            continue
        if a.cwd and not info["cwd"]:
            continue
        rows.append(info)
    rows.sort(key=lambda r: r["end"] or limit, reverse=True)
    if a.json:
        print(json.dumps([{**r, "start": str(r["start"]), "end": str(r["end"])} for r in rows], ensure_ascii=False, indent=2))
        return
    print(f"대화 {len(rows)}개 (최근 {a.days}일" + (f", 작업 폴더 {a.cwd}" if a.cwd else "") + ")")
    print("| 세션 | 시작 | 마지막 | 크기 | 작업 폴더 | 첫 지시 |")
    print("|---|---|---|---|---|---|")
    for r in rows:
        print("| {} | {} | {} | {} | {} | {} |".format(
            r["id"][:8], stamp(r["start"]) if r["start"] else "?", stamp(r["end"]) if r["end"] else "?",
            human(r["size"]), r["cwd"], r["first"].replace("|", "/")))


# ---------------------------------------------------------------- 대화에서 만진 파일 찾기
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
READ_TOOLS = {"Read"}


def tool_uses(path):
    for rec in iter_records(path):
        if rec.get("type") != "assistant":
            continue
        for b in (rec.get("message") or {}).get("content") or []:
            if isinstance(b, dict) and b.get("type") == "tool_use":
                yield rec, b


def cmd_touched(a):
    written, read = {}, {}
    for s in a.sessions:
        p = find_session(s)
        for _, b in tool_uses(p):
            inp = b.get("input") or {}
            fp = inp.get("file_path") or inp.get("notebook_path")
            if not fp:
                continue
            if b.get("name") in WRITE_TOOLS:
                written[fp] = written.get(fp, 0) + 1
            elif b.get("name") in READ_TOOLS:
                read[fp] = read.get(fp, 0) + 1
    read = {k: v for k, v in read.items() if k not in written}

    def show(title, d):
        print(f"\n## {title} ({len(d)}개)")
        print("| 파일 | 횟수 | 지금 | 크기 | 자리 |")
        print("|---|---|---|---|---|")
        for fp in sorted(d):
            ex = os.path.isfile(fp)
            where = "" if not a.root else ("작업 폴더 안" if is_under(fp, a.root) else "작업 폴더 밖")
            print(f"| {fp} | {d[fp]} | {'있음' if ex else '없음'} | {human(os.path.getsize(fp)) if ex else '-'} | {where} |")

    show("대화에서 만들거나 고친 파일", written)
    show("대화에서 읽기만 한 파일", read)
    print("\n주의: 셸 명령(Bash·PowerShell)이나 다른 프로그램이 만든 파일은 여기 잡히지 않음. 결과 폴더는 직접 확인할 것.")
    if a.out:
        pool = sorted(set(written) | set(read)) if a.with_read else sorted(written)
        keep = [fp for fp in pool if os.path.isfile(fp)]
        write_text(a.out, "\n".join(keep) + ("\n" if keep else ""))
        what = "만들거나 고치거나 읽은" if a.with_read else "만들거나 고친"
        print(f"{what} 파일 중 지금 있는 {len(keep)}개를 {a.out} 에 적음 (collect --from-list 에 씀)")
        if not a.with_read and read:
            print(f"읽기만 한 파일 {len(read)}개는 목록에 넣지 않음. 실행에 필요한 것이면 collect 에 직접 적거나 --with-read 를 붙임")


# ---------------------------------------------------------------- 대화 내보내기
def tool_line(b):
    """도구 호출 한 줄 요약."""
    name, inp = b.get("name", "?"), b.get("input") or {}
    for key in ("file_path", "notebook_path", "description", "command", "pattern", "query", "url", "prompt", "skill"):
        if inp.get(key):
            val = " ".join(str(inp[key]).split())
            return f"- 도구 {name}: {val[:160]}"
    return f"- 도구 {name}"


def render_session(path, pc, with_results=False):
    info = session_info(path, deep=True)
    out = [f"# 대화 전문 — {stamp(info['start']) if info['start'] else '?'} · {pc}", "",
           f"- 세션: `{info['id']}`", f"- PC: {pc}", f"- 작업 폴더: `{info['cwd']}`",
           f"- 기간: {stamp(info['start']) if info['start'] else '?'} ~ {stamp(info['end']) if info['end'] else '?'}",
           f"- 사용자 발화: {info['users']}회", "",
           "> jsonl 원본을 `handoff.py export` 가 그대로 옮긴 것. 사용자 말은 원문, 도구 호출은 한 줄 요약"
           + ("(결과는 앞부분만)" if with_results else "(결과는 뺌)") + ". 손으로 고치지 않음.", ""]
    last = None
    for rec in iter_records(path):
        if rec.get("isSidechain"):
            continue
        t = local_time(rec.get("timestamp", "")) if rec.get("timestamp") else None
        hhmm = t.strftime("%m-%d %H:%M") if t else ""
        if rec.get("type") == "user":
            txt = user_text(rec)
            if txt:
                out += ["", f"## [{hhmm}] 사용자", "", txt, ""]
                last = "user"
            elif with_results:
                for b in (rec.get("message") or {}).get("content") or []:
                    if isinstance(b, dict) and b.get("type") == "tool_result":
                        c = b.get("content")
                        if isinstance(c, list):
                            c = "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
                        c = " ".join(str(c or "").split())[:300]
                        out.append(f"  - 결과{'(오류)' if b.get('is_error') else ''}: {c}")
        elif rec.get("type") == "assistant":
            for b in (rec.get("message") or {}).get("content") or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text" and b.get("text", "").strip():
                    if last != "assistant":
                        out += ["", f"## [{hhmm}] Claude", ""]
                    elif out and out[-1].startswith("- 도구 "):
                        out.append("")
                    out += [b["text"].strip(), ""]
                    last = "assistant"
                elif b.get("type") == "tool_use":
                    if last != "assistant":
                        out += ["", f"## [{hhmm}] Claude", ""]
                    out.append(tool_line(b))
                    last = "assistant"
    return info, "\n".join(out).rstrip() + "\n"


def cmd_export(a):
    bundle = need_bundle(a.bundle)
    pc = pc_id(bundle)
    md = meta_dir(bundle)
    raw_dir = os.path.join(md, "raw_jsonl", safe_name(pc))
    os.makedirs(raw_dir, exist_ok=True)
    for s in a.sessions:
        src = find_session(s)
        dst = os.path.join(raw_dir, os.path.basename(src))
        if os.path.isfile(dst) and os.path.getsize(dst) > os.path.getsize(src):
            print(f"알림: 묶음 안의 원본이 더 큼 → 원본 복사는 건너뜀 ({os.path.basename(src)})")
        else:
            shutil.copy2(src, dst)
        info, text = render_session(dst, pc, a.with_results)
        start = info["start"].strftime("%Y-%m-%d_%H%M") if info["start"] else "날짜모름"
        name = f"{start}_{safe_name(pc)}_{info['id'][:8]}.md"
        write_text(os.path.join(md, "대화전문", name), text)
        print(f"대화 넣음: {META}/대화전문/{name}  (사용자 발화 {info['users']}회, 원본 {human(info['size'])})")
    print("주의: 대화에 비밀번호·토큰을 붙여 넣은 적이 있으면 check 가 알려 줌. 묶음을 남에게 넘기기 전에 확인할 것.")


# ---------------------------------------------------------------- 파일 모으기
def rel_in_bundle(src, root, man=None, pc=None):
    """원본 경로 → 작업물 안의 상대 경로.

    작업 폴더 안이면 그 안에서의 상대 경로 그대로.
    밖이면 `_밖/<바로 위 폴더 이름>/<파일 이름>` (경로가 길어지지 않게 짧게 줄임).
    """
    src = os.path.abspath(src)
    if root and is_under(src, root):
        return os.path.relpath(src, os.path.abspath(root)).replace(os.sep, "/")
    parent = safe_name(os.path.basename(os.path.dirname(src)) or "루트")
    rel = f"{OUTSIDE}/{parent}/{os.path.basename(src)}"
    known = ((man or {}).get("files", {}).get(rel) or {}).get("origins", {}).get(pc)
    if known and norm(known) != norm(src):
        # 이름이 같은 다른 파일이 이미 그 자리에 있으면 폴더 이름에 짧은 꼬리를 붙임
        tail = hashlib.sha256(norm(src).encode("utf-8")).hexdigest()[:6]
        rel = f"{OUTSIDE}/{parent}_{tail}/{os.path.basename(src)}"
    return rel


def expand_sources(paths, bundle):
    files = []
    for p in paths:
        p = os.path.abspath(os.path.expanduser(p))
        if is_under(p, bundle):
            continue
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            for dp, dn, fn in os.walk(p):
                dn[:] = [d for d in dn if d not in SKIP_DIRS and not is_under(os.path.join(dp, d), bundle)]
                files += [os.path.join(dp, f) for f in fn if not skip_file(f)]
        else:
            print(f"없음(건너뜀): {p}")
    return files


def cmd_collect(a):
    bundle = need_bundle(a.bundle)
    man = load_manifest(bundle)
    if man.get("mode") == "inplace":
        die("제자리 방식 묶음임: 작업 폴더가 곧 묶음이라 파일을 따로 모으지 않음")
    pc = pc_id(bundle)
    root = os.path.abspath(os.path.expanduser(a.root))
    if not os.path.isdir(root):
        die(f"작업 폴더가 없음: {root}")
    man.setdefault("roots", {})[pc] = root
    sources = list(a.paths)
    if a.from_list:
        with open(a.from_list, encoding="utf-8") as f:
            sources += [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
    if not sources:
        die("모을 파일이 없음. 경로를 적거나 --from-list 를 줌")
    limit = a.max_mb * 1024 * 1024
    counts = {"새로": 0, "갱신": 0, "같음": 0, "충돌": 0, "큰 파일": 0}
    for src in expand_sources(sources, bundle):
        rel = rel_in_bundle(src, root, man, pc)
        dst = os.path.join(bundle, WORK, *rel.split("/"))
        size = os.path.getsize(src)
        if size > limit:
            counts["큰 파일"] += 1
            entry = {"path": src, "pc": pc, "size": size, "why": f"{a.max_mb} MB 넘음"}
            man["skipped"] = [s for s in man.get("skipped", []) if s.get("path") != src] + [entry]
            print(f"큰 파일(건너뜀): {src} ({human(size)})")
            continue
        h = sha256(src)
        ent = man["files"].get(rel)
        if ent and os.path.isfile(dst):
            cur = sha256(dst)
            if cur == h:
                counts["같음"] += 1
                ent.setdefault("origins", {})[pc] = src
                ent["sha256"] = h
                continue
            if cur != ent.get("sha256"):
                # 묶음 쪽도 마지막 맞춤 뒤에 바뀜 → 어느 쪽이 맞는지 사람이 정해야 함
                counts["충돌"] += 1
                print(f"충돌(그대로 둠): {rel} — 묶음 쪽과 원본 쪽이 둘 다 바뀜")
                continue
            counts["갱신"] += 1
        else:
            counts["새로"] += 1
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        ent = ent or {"origins": {}}
        ent.update({"sha256": h, "size": size, "synced_at": stamp(), "synced_on": pc})
        ent["origins"][pc] = src
        man["files"][rel] = ent
    save_manifest(bundle, man)
    print("모으기 끝: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    if counts["충돌"]:
        print("충돌 난 파일은 두 쪽을 비교해 사용자에게 어느 쪽을 살릴지 물을 것")
    if counts["큰 파일"]:
        print(f"건너뛴 큰 파일은 {HANDOFF} '파일이 있는 곳'에 위치를 적고, 필요하면 --max-mb 를 올려 다시 모음")


def render_file_list(bundle, man):
    lines = ["# 파일 목록", "", f"작업 이름: {man.get('name', '')} · 방식: {'제자리' if man.get('mode') == 'inplace' else '모으기'}",
             "", "`handoff.py` 가 고쳐 씀(손으로 고치지 않음). 원본 자리는 PC 마다 따로 적힘.", ""]
    if man.get("roots"):
        lines += ["## PC 별 원래 작업 폴더", ""] + [f"- {pc}: `{r}`" for pc, r in man["roots"].items()] + [""]
    lines += [f"## 묶음에 든 파일 ({len(man.get('files', {}))}개)", "", "| 묶음 안 경로 (작업물/) | 크기 | 마지막 맞춤 | 원래 자리 |", "|---|---|---|---|"]
    for rel in sorted(man.get("files", {})):
        e = man["files"][rel]
        org = "<br>".join(f"{pc}: `{p}`" for pc, p in e.get("origins", {}).items())
        lines.append(f"| {rel} | {human(e.get('size', 0))} | {e.get('synced_at', '')} · {e.get('synced_on', '')} | {org} |")
    if man.get("skipped"):
        lines += ["", "## 묶음에 넣지 않은 큰 파일", "", "| 파일 | PC | 크기 | 까닭 |", "|---|---|---|---|"]
        lines += [f"| `{s['path']}` | {s.get('pc', '')} | {human(s.get('size', 0))} | {s.get('why', '')} |" for s in man["skipped"]]
    write_text(os.path.join(meta_dir(bundle), "파일목록.md"), "\n".join(lines) + "\n")


# ---------------------------------------------------------------- 비교·되가져오기
def work_files(bundle):
    base = os.path.join(bundle, WORK)
    out = {}
    for dp, dn, fn in os.walk(base):
        dn[:] = [d for d in dn if d not in SKIP_DIRS]
        for f in fn:
            if skip_file(f):
                continue
            full = os.path.join(dp, f)
            out[os.path.relpath(full, base).replace(os.sep, "/")] = full
    return out


def origin_for(rel, ent, man, pc, root_override=None):
    """이 PC 에서 이 파일이 돌아갈 자리. 모르면 None."""
    root = root_override or man.get("roots", {}).get(pc)
    if rel.startswith(OUTSIDE + "/"):
        return (ent or {}).get("origins", {}).get(pc)  # 작업 폴더 밖 파일은 이 PC 에서 적어 둔 자리로만
    if root:
        return os.path.join(root, *rel.split("/"))
    return (ent or {}).get("origins", {}).get(pc)


def compare(bundle, man, pc, root_override=None):
    rows = []
    present = work_files(bundle)
    for rel in sorted(set(present) | set(man.get("files", {}))):
        ent = man["files"].get(rel)
        base = (ent or {}).get("sha256")
        bpath = present.get(rel)
        bh = sha256(bpath) if bpath else None
        opath = origin_for(rel, ent, man, pc, root_override)
        oh = sha256(opath) if opath and os.path.isfile(opath) else None
        if not bpath:
            state = "묶음에서 없어짐"
        elif not opath:
            state = "이 PC 에 자리 없음"
        elif oh is None:
            state = "원본 없음(새 파일)"
        elif bh == oh:
            state = "같음"
        elif base is None:
            state = "충돌(기준 없음)"
        elif bh != base and oh == base:
            state = "묶음이 새것"
        elif bh == base and oh != base:
            state = "원본이 새것"
        else:
            state = "충돌(둘 다 바뀜)"
        rows.append({"rel": rel, "state": state, "bundle": bpath, "origin": opath, "bh": bh, "oh": oh})
    return rows


def print_compare(rows):
    counts = {}
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
    print("비교: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "파일 없음"))
    shown = [r for r in rows if r["state"] != "같음"]
    if shown:
        print("| 상태 | 묶음 안 경로 | 이 PC 의 원래 자리 |")
        print("|---|---|---|")
        for r in shown:
            print(f"| {r['state']} | {r['rel']} | {r['origin'] or '-'} |")


def latest(path, pattern="*.md"):
    if not os.path.isdir(path):
        return None
    names = sorted(f for f in os.listdir(path) if fnmatch.fnmatch(f, pattern) and f != "README.md")
    return names[-1] if names else None


def cmd_status(a):
    bundle = need_bundle(a.bundle)
    man = load_manifest(bundle)
    pc = pc_id(bundle)
    md = meta_dir(bundle)
    pcs = read_json(os.path.join(md, PCS), {})
    print(f"작업 이름: {man.get('name')}")
    print(f"방식: {'제자리(작업 폴더가 곧 묶음)' if man.get('mode') == 'inplace' else '모으기(작업물/ 에 사본)'}")
    print(f"이 PC: {pc}" + ("" if host() in pcs else "  ← 이 묶음에 처음 온 PC (pc 로 등록할 것)"))
    print("등록된 PC: " + (", ".join(p.get("alias") or h for h, p in pcs.items()) or "없음"))
    hp = os.path.join(bundle, HANDOFF)
    if os.path.isfile(hp):
        t = dt.datetime.fromtimestamp(os.path.getmtime(hp)).astimezone()
        print(f"{HANDOFF}: 마지막으로 고친 때 {stamp(t)}")
    print(f"대화기록 최근: {latest(os.path.join(md, '대화기록')) or '없음'} · 대화전문 {len(os.listdir(os.path.join(md, '대화전문')))}개")
    if man.get("mode") != "inplace":
        total = sum(e.get("size", 0) for e in man["files"].values())
        print(f"묶음에 든 파일: {len(man['files'])}개, {human(total)} · 넣지 않은 큰 파일 {len(man.get('skipped', []))}개")
        knows_here = pc in man.get("roots", {}) or any(pc in e.get("origins", {}) for e in man["files"].values())
        if knows_here:
            print_compare(compare(bundle, man, pc))
        else:
            # 원래 작업 폴더가 없는 PC (묶음 안에서 바로 일하는 PC): 묶음 쪽에서 바뀐 것만 보여 줌
            present = work_files(bundle)
            changed = [r for r, f in present.items() if r in man["files"] and sha256(f) != man["files"][r].get("sha256")]
            added = [r for r in present if r not in man["files"]]
            gone = [r for r in man["files"] if r not in present]
            print(f"이 PC 에는 원래 작업 폴더가 적혀 있지 않음(묶음 안에서 바로 일하는 PC). 마지막 맞춤 뒤 묶음에서: 고친 파일 {len(changed)}, 새 파일 {len(added)}, 없어진 파일 {len(gone)}")
            for label, items in (("고침", changed), ("새 파일", added), ("없어짐", gone)):
                for r in sorted(items):
                    print(f"- {label}: {WORK}/{r}")


def cmd_return(a):
    bundle = need_bundle(a.bundle)
    man = load_manifest(bundle)
    if man.get("mode") == "inplace":
        die("제자리 방식 묶음임: 작업 폴더가 곧 묶음이라 되가져올 것이 없음")
    pc = pc_id(bundle)
    root = os.path.abspath(os.path.expanduser(a.root)) if a.root else None
    if root:
        man.setdefault("roots", {})[pc] = root
    rows = compare(bundle, man, pc, root)
    print_compare(rows)
    todo = [r for r in rows if r["state"] in ("묶음이 새것", "원본 없음(새 파일)")]
    conflicts = [r for r in rows if r["state"].startswith("충돌")]
    if not a.apply:
        print(f"\n(미리 보기) 되가져올 파일 {len(todo)}개, 충돌 {len(conflicts)}개. 사용자가 확인하면 --apply 를 붙여 실제로 복사함.")
        if conflicts:
            print("충돌은 --apply 로도 복사하지 않음. 두 쪽을 비교해 사용자에게 물을 것.")
        return
    backup = os.path.join(meta_dir(bundle), "되돌리기", now().strftime("%Y-%m-%d_%H%M%S") + "_" + safe_name(pc))
    done = 0
    for r in todo:
        if os.path.isfile(r["origin"]):
            b = os.path.join(backup, *r["rel"].split("/"))
            os.makedirs(os.path.dirname(b), exist_ok=True)
            shutil.copy2(r["origin"], b)   # 덮어쓰기 전의 원본을 먼저 보관
        os.makedirs(os.path.dirname(r["origin"]), exist_ok=True)
        shutil.copy2(r["bundle"], r["origin"])
        ent = man["files"].setdefault(r["rel"], {"origins": {}})
        ent.update({"sha256": r["bh"], "size": os.path.getsize(r["bundle"]), "synced_at": stamp(), "synced_on": pc})
        ent.setdefault("origins", {})[pc] = r["origin"]
        done += 1
    for r in rows:   # 이미 같은 파일도 기준을 지금 값으로 맞춤
        if r["state"] == "같음" and r["rel"] in man["files"]:
            man["files"][r["rel"]]["sha256"] = r["bh"]
            man["files"][r["rel"]].setdefault("origins", {})[pc] = r["origin"]
    save_manifest(bundle, man)
    print(f"\n되가져옴: {done}개." + (f" 덮어쓰기 전 사본: {backup}" if os.path.isdir(backup) else " 덮어쓴 파일 없음."))
    if conflicts:
        print(f"충돌 {len(conflicts)}개는 그대로 둠.")


# ---------------------------------------------------------------- 점검·압축
def cmd_check(a):
    bundle = need_bundle(a.bundle)
    md = meta_dir(bundle)
    problems, warns = [], []
    total = 0
    for dp, dn, fn in os.walk(bundle):
        for f in fn:
            full = os.path.join(dp, f)
            rel = os.path.relpath(full, bundle)
            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            total += size
            if len(full) > 240:
                warns.append(f"경로가 김({len(full)}자, Windows 260자 제한에 가까움): {rel}")
            if f.startswith("~$") or f.endswith(".tmp"):
                warns.append(f"임시·잠금 파일(프로그램을 닫고 지울 것): {rel}")
            ext = os.path.splitext(f)[1].lower()
            if ext in TEXT_EXT and size < 20 * 1024 * 1024:
                with open(full, "rb") as fh:
                    data = fh.read()
                if b"\x00" in data and not data.startswith((b"\xff\xfe", b"\xfe\xff")):
                    problems.append(f"NUL 바이트가 섞인 글 파일: {rel}")
                in_logs = is_under(full, md) or f == HANDOFF
                if in_logs and ext in (".md", ".jsonl", ".txt"):
                    text = data.decode("utf-8", errors="replace")
                    for label, pat in SECRET_PATTERNS:
                        m = pat.search(text)
                        if m:
                            line = text.count("\n", 0, m.start()) + 1
                            warns.append(f"{label}(으)로 보이는 글: {rel} {line}번째 줄")
            elif ext == ".jsonl" and is_under(full, md):
                hits = 0
                with open(full, encoding="utf-8", errors="replace") as fh:
                    for n, line in enumerate(fh, 1):
                        for label, pat in SECRET_PATTERNS[:5]:
                            if pat.search(line):
                                hits += 1
                                if hits <= 3:
                                    warns.append(f"{label}(으)로 보이는 글: {rel} {n}번째 줄")
                                break
                if hits > 3:
                    warns.append(f"… {rel} 에 같은 종류가 {hits - 3}줄 더 있음")
    hp = os.path.join(bundle, HANDOFF)
    if not os.path.isfile(hp):
        problems.append(f"{HANDOFF} 가 없음")
    else:
        with open(hp, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        n = text.count("(채울 것")
        if n:
            problems.append(f"{HANDOFF} 에 아직 안 채운 칸이 {n}곳 있음")
        log = latest(os.path.join(md, "대화기록"))
        if log:
            lt = os.path.getmtime(os.path.join(md, "대화기록", log))
            if lt - os.path.getmtime(hp) > 600:
                warns.append(f"{HANDOFF} 가 대화기록({log})보다 오래됨 → 멈추기 전에 새로 쓸 것")
        else:
            warns.append("대화기록이 아직 없음")
    if not os.listdir(os.path.join(md, "대화전문")):
        warns.append("대화전문이 없음 (Claude Code 대화면 export 를 돌릴 것. 채팅·Cowork 면 대화기록으로 대신함)")
    print(f"묶음 크기: {human(total)}")
    for p in problems:
        print("고칠 것: " + p)
    for w in warns:
        print("볼 것: " + w)
    if not problems and not warns:
        print("문제 없음")
    sys.exit(1 if problems else 0)


def cmd_zip(a):
    bundle = need_bundle(a.bundle)
    out = a.out or os.path.join(os.path.dirname(bundle), f"{os.path.basename(bundle)}_{now().strftime('%Y-%m-%d_%H%M')}.zip")
    out = os.path.abspath(out)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for dp, dn, fn in os.walk(bundle):
            dn[:] = [d for d in dn if d not in ("__pycache__", ".git")]
            for f in fn:
                full = os.path.join(dp, f)
                if skip_file(f) or os.path.abspath(full) == out:
                    continue
                z.write(full, os.path.join(os.path.basename(bundle), os.path.relpath(full, bundle)))
                n += 1
    print(f"zip 하나로 묶음: {out} ({n}개 파일, {human(os.path.getsize(out))})")


def main():
    ap = argparse.ArgumentParser(description="pc-handoff: 대화와 파일을 한 폴더에 모아 PC 사이를 오가게 함")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="묶음 폴더를 처음 만듦")
    p.add_argument("bundle"); p.add_argument("--name", required=True)
    p.add_argument("--alias", help="이 PC 를 부르는 이름 (예: 연구실PC)")
    p.add_argument("--inplace", action="store_true", help="지금 작업 폴더를 그대로 묶음으로 씀")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("pc", help="이 PC 를 묶음에 등록함")
    p.add_argument("bundle"); p.add_argument("--alias"); p.add_argument("--note")
    p.set_defaults(fn=cmd_pc)

    p = sub.add_parser("sessions", help="이 PC 의 Claude Code 대화 목록")
    p.add_argument("--cwd"); p.add_argument("--days", type=int, default=14)
    p.add_argument("--all", action="store_true"); p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_sessions)

    p = sub.add_parser("touched", help="대화에서 만들고 고치고 읽은 파일 목록")
    p.add_argument("sessions", nargs="+"); p.add_argument("--root"); p.add_argument("--out")
    p.add_argument("--with-read", action="store_true", help="--out 목록에 읽기만 한 파일도 넣음")
    p.set_defaults(fn=cmd_touched)

    p = sub.add_parser("export", help="대화 원본과 읽기 좋은 전문을 묶음에 넣음")
    p.add_argument("bundle"); p.add_argument("sessions", nargs="+")
    p.add_argument("--with-results", action="store_true", help="도구 결과 앞부분도 넣음")
    p.set_defaults(fn=cmd_export)

    p = sub.add_parser("collect", help="관련 파일을 묶음의 작업물/ 로 복사함")
    p.add_argument("bundle"); p.add_argument("paths", nargs="*")
    p.add_argument("--root", required=True, help="이 PC 의 원래 작업 폴더")
    p.add_argument("--from-list"); p.add_argument("--max-mb", type=int, default=200)
    p.set_defaults(fn=cmd_collect)

    p = sub.add_parser("status", help="묶음의 지금 상태와 원본과의 차이")
    p.add_argument("bundle"); p.set_defaults(fn=cmd_status)

    p = sub.add_parser("return", help="묶음에서 바뀐 파일을 이 PC 의 원래 자리로 되가져옴")
    p.add_argument("bundle"); p.add_argument("--root", help="이 PC 의 원래 작업 폴더 (처음 온 PC 면 필요)")
    p.add_argument("--apply", action="store_true", help="실제로 복사함 (없으면 미리 보기)")
    p.set_defaults(fn=cmd_return)

    p = sub.add_parser("check", help="옮기기 전 점검 (NUL 바이트, 빈 칸, 비밀 값, 긴 경로)")
    p.add_argument("bundle"); p.set_defaults(fn=cmd_check)

    p = sub.add_parser("zip", help="묶음을 zip 하나로 만듦")
    p.add_argument("bundle"); p.add_argument("--out"); p.set_defaults(fn=cmd_zip)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
