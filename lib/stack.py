#!/usr/bin/env python3
"""Data layer for llmctl.

Manages settings, the model catalog (models/*.yaml), enabled models and
named API keys, and generates the llama-swap configuration from them.

All commands: python3 lib/stack.py --help
"""
import argparse
import datetime
import json
import os
import re
import secrets
import shlex
import sys
from pathlib import Path

import yaml

STACK_DIR = Path(os.environ.get("STACK_DIR", Path(__file__).resolve().parent.parent))
CATALOG = STACK_DIR / "models"
STATE = Path(os.environ.get("LLM_STATE", STACK_DIR / "state"))
SETTINGS = STATE / "settings.yaml"
DEFAULT_SETTINGS = STACK_DIR / "templates" / "settings.default.yaml"
ENABLED = STATE / "enabled.txt"
ETC = Path(os.environ.get("LLM_ETC", "/etc/llama-swap"))
KEYS = ETC / "keys.tsv"

ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


def die(msg, code=1):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def warn(msg):
    print(f"WARNING: {msg}", file=sys.stderr)


# ---------------------------------------------------------------- Settings

def load_settings():
    data = yaml.safe_load(DEFAULT_SETTINGS.read_text()) or {}
    if SETTINGS.exists():
        data.update(yaml.safe_load(SETTINGS.read_text()) or {})
    return data


def save_settings(data):
    STATE.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


# ------------------------------------------------------------ Model catalog

def load_models():
    models = {}
    for f in sorted(CATALOG.glob("*.yaml")):
        m = yaml.safe_load(f.read_text()) or {}
        mid = m.get("id")
        if not mid or not ID_RE.match(mid):
            warn(f"{f.name}: invalid or missing id – skipped")
            continue
        if m.get("engine") not in ("vllm", "llamacpp"):
            warn(f"{f.name}: engine must be vllm or llamacpp – skipped")
            continue
        if not m.get("hf_repo"):
            warn(f"{f.name}: hf_repo missing – skipped")
            continue
        m["_file"] = str(f)
        models[mid] = m
    return models


def split_args(items):
    """List of 'flag value' strings -> token list."""
    tokens = []
    for item in items or []:
        tokens.extend(shlex.split(str(item)))
    return tokens


def enabled_ids():
    if not ENABLED.exists():
        return []
    return [l.strip() for l in ENABLED.read_text().splitlines() if l.strip()]


def save_enabled(ids):
    STATE.mkdir(parents=True, exist_ok=True)
    seen = []
    for i in ids:
        if i not in seen:
            seen.append(i)
    ENABLED.write_text("".join(f"{i}\n" for i in seen))


def hf_cache_dir(settings, repo):
    return Path(settings["models_dir"]) / "hf" / "hub" / ("models--" + repo.replace("/", "--"))


def gguf_dir(settings, mid):
    return Path(settings["models_dir"]) / "gguf" / mid


def find_gguf(settings, m):
    """(main file, mmproj) in the model's local GGUF directory."""
    d = gguf_dir(settings, m["id"])
    files = sorted(p for p in d.rglob("*.gguf")) if d.exists() else []
    mmproj = [p for p in files if "mmproj" in p.name.lower()]
    main = [p for p in files if p not in mmproj]
    # For split files, use the first part
    first = [p for p in main if re.search(r"-0*1-of-\d+\.gguf$", p.name)]
    main_file = (first or main or [None])[0]
    return main_file, (mmproj[0] if mmproj else None)


def is_downloaded(settings, m):
    if m["engine"] == "llamacpp":
        return find_gguf(settings, m)[0] is not None
    d = hf_cache_dir(settings, m["hf_repo"])
    snaps = list((d / "snapshots").glob("*/*")) if d.exists() else []
    incomplete = list((d / "blobs").glob("*.incomplete")) if d.exists() else []
    return bool(snaps) and not incomplete


# ---------------------------------------------------------------- API keys

def slugify(name):
    s = name.strip().lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s


def load_keys():
    keys = []
    if KEYS.exists():
        for line in KEYS.read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 3:
                keys.append({"slug": parts[0], "name": parts[1], "key": parts[2],
                             "created": parts[3] if len(parts) > 3 else ""})
    return keys


def save_keys(keys):
    ETC.mkdir(parents=True, exist_ok=True)
    tmp = KEYS.with_suffix(".tmp")
    old = os.umask(0o077)
    try:
        lines = ["# id\tname\tkey\tcreated  (managed by llmctl key …)"]
        lines += [f"{u['slug']}\t{u['name']}\t{u['key']}\t{u['created']}" for u in keys]
        tmp.write_text("\n".join(lines) + "\n")
        os.chmod(tmp, 0o600)
        tmp.replace(KEYS)
    finally:
        os.umask(old)


def new_key():
    return "sk-" + secrets.token_hex(24)


# ------------------------------------------------------------ YAML-Ausgabe

class Literal(str):
    pass


def _literal(dumper, data):
    return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")


yaml.SafeDumper.add_representer(Literal, _literal)


def q(tok):
    return shlex.quote(str(tok))


def arg_lines(tokens):
    """Group tokens into lines: each option starts a new line."""
    lines, cur = [], []
    for t in tokens:
        if re.match(r"^--?[A-Za-z]", t) and cur:
            lines.append(" ".join(q(x) for x in cur))
            cur = []
        cur.append(t)
    if cur:
        lines.append(" ".join(q(x) for x in cur))
    return lines


MOD_SCRIPT = (
    'WS=$PWD; for m in $LLM_MODS; do mkdir -p $WS/mods/$m; cp -r /opt/llm-mods/$m/. $WS/mods/$m/; '
    '(export WORKSPACE_DIR=$WS; cd $WS/mods/$m && chmod +x run.sh && ./run.sh) '
    '|| echo "WARNING: mod $m failed"; done; cd $WS; exec vllm "$@"'
)


def build_vllm(m, settings):
    mods = list(m.get("mods") or [])
    lines = [
        "${vllm_run} --name llmswap-${MODEL_ID}",
        "-p 127.0.0.1:${PORT}:8000",
        "${vllm_mounts}",
    ]
    for k, v in (m.get("env") or {}).items():
        lines.append(f"-e {q(f'{k}={v}')}")
    if mods:
        # run eugr mods (patches/chat templates) inside the container before start
        lines += [
            f"-e LLM_MODS={q(' '.join(mods))}",
            f"-v {q(settings.get('eugr_dir', '/opt/spark-vllm-docker') + '/mods')}:/opt/llm-mods:ro",
            "--entrypoint bash",
            q(m["image"]),
            f"-c {q(MOD_SCRIPT)} llm",
        ]
    else:
        lines += ["--entrypoint vllm", q(m["image"])]
    lines += [
        f"serve {q(m['hf_repo'])}",
        "--served-model-name ${MODEL_ID}",
        "--host 0.0.0.0 --port 8000",
    ]
    lines += arg_lines(split_args(m.get("args")))
    entry = {
        "name": m.get("name", m["id"]),
        "cmd": Literal("\n".join(lines) + "\n"),
        "cmdStop": "docker stop llmswap-${MODEL_ID}",
        "proxy": "http://127.0.0.1:${PORT}",
        "checkEndpoint": "/health",
        # pass aliases (default, 120b …) to vLLM as the real name
        "useModelName": m["id"],
    }
    return entry


def build_llamacpp(m, settings):
    main, mmproj = find_gguf(settings, m)
    if main is None:
        return None
    lines = ["${llama_server}", "--host 127.0.0.1 --port ${PORT}", f"-m {q(main)}"]
    if mmproj is not None and m.get("vision", False):
        lines.append(f"--mmproj {q(mmproj)}")
    lines += arg_lines(split_args(m.get("args")))
    return {
        "name": m.get("name", m["id"]),
        "cmd": Literal("\n".join(lines) + "\n"),
        "proxy": "http://127.0.0.1:${PORT}",
        "checkEndpoint": "/health",
    }


def genconfig(out_path, allow_open=False):
    s = load_settings()
    models = load_models()
    users = load_keys()
    if not users and not allow_open:
        die("There are no API keys – the API would be open. Run 'llmctl key add <name>' first.")

    md = s["models_dir"]
    enabled = [i for i in enabled_ids() if i in models]
    missing = [i for i in enabled_ids() if i not in models]
    for i in missing:
        warn(f"enabled model '{i}' is missing from the catalog – skipped")

    default = s.get("default_model")
    if default not in enabled:
        default = enabled[0] if enabled else None

    cfg = {
        "healthCheckTimeout": int(s.get("health_check_timeout", 3600)),
        "logLevel": "info",
        "startPort": int(s.get("start_port", 5800)),
        "globalTTL": 0,
        "includeAliasesInList": False,
        "sendLoadingState": False,
        "macros": {
            "models_dir": md,
            "llama_server": s.get("llama_server", "/opt/llama.cpp/build/bin/llama-server"),
            # seccomp=unconfined: io_uring (PLE tables of Flash Next)
            # memlock=-1: io_uring buffers of the b12x loader; stack: NVIDIA recommendation
            "vllm_run": "docker run --rm --init --gpus all --ipc=host --shm-size=16g "
                        + ("--privileged " if s.get("docker_privileged") else "--security-opt seccomp=unconfined ")
                        + "--ulimit memlock=-1:-1 --ulimit stack=67108864 --ulimit nofile=1048576:1048576",
            "vllm_mounts": " ".join([
                "-e HF_HOME=/root/.cache/huggingface",
                f"-v {md}/hf:/root/.cache/huggingface",
                f"-v {md}/cache/vllm:/root/.cache/vllm",
                f"-v {md}/cache/flashinfer:/root/.cache/flashinfer",
                f"-v {md}/cache/b12x:/root/.cache/b12x",
                f"-v {md}/cache/triton:/root/.triton",
            ]),
        },
        "apiKeys": [u["key"] for u in users],
        "models": {},
    }

    members = []
    for mid in enabled:
        m = models[mid]
        if m["engine"] == "vllm":
            entry = build_vllm(m, s)
        else:
            entry = build_llamacpp(m, s)
            if entry is None:
                warn(f"'{mid}': no GGUF file in {gguf_dir(s, mid)} – skipped")
                continue
        if m.get("description"):
            entry["description"] = m["description"]
        aliases = list(m.get("aliases") or [])
        if mid == default:
            entry["ttl"] = 0
            aliases = ["default"] + [a for a in aliases if a != "default"]
        else:
            entry["ttl"] = int(m.get("ttl", s.get("default_ttl", 1800)))
            aliases = [a for a in aliases if a != "default"]
        if aliases:
            entry["aliases"] = aliases
        if m.get("filters"):
            entry["filters"] = m["filters"]
        cfg["models"][mid] = entry
        members.append(mid)

    if members:
        cfg["routing"] = {"router": {"use": "group", "settings": {"groups": {
            "modelle": {"swap": True, "exclusive": True, "members": members}}}}}
        if default in members:
            cfg["hooks"] = {"on_startup": {"preload": [default]}}

    header = (
        "# GENERATED by llmctl – do not edit by hand.\n"
        "# Models: models/*.yaml in the stack repo, settings: state/settings.yaml,\n"
        "# API keys: llmctl key …\n"
        f"# Generated: {datetime.datetime.now():%Y-%m-%d %H:%M}\n"
    )
    text = header + yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True, width=1000)
    yaml.safe_load(text)  # self-check
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".tmp")
    old = os.umask(0o027)
    try:
        tmp.write_text(text)
        tmp.replace(out)
    finally:
        os.umask(old)
    print(f"{out}: {len(members)} model(s), {len(users)} key(s), default: {default or '-'}")


# --------------------------------------------------------- Recipe import

def from_recipe(path, mid, name=None):
    r = yaml.safe_load(Path(path).read_text()) or {}
    model = r.get("model")
    defaults = dict(r.get("defaults") or {})
    # Single Spark: no tensor parallelism across nodes, no Ray
    defaults.update({"host": "0.0.0.0", "port": 8000, "tensor_parallel": 1,
                     "tp": 1, "pipeline_parallel": 1})
    if model:
        defaults.setdefault("model", model)

    def render(text):
        text = str(text)
        for k, v in defaults.items():
            text = text.replace("{" + str(k) + "}", str(v))
        return text.replace("{{", "{").replace("}}", "}")

    cmd = r.get("command") or r.get("cmd") or r.get("serve_command")
    if not cmd:
        die("Recipe has no 'command' field – please add the model manually.")
    cmd = render(cmd).replace("\\\n", " ")
    toks = shlex.split(cmd)
    if "serve" not in toks:
        die("No 'vllm serve' found in the recipe command.")
    rest = toks[toks.index("serve") + 1:]
    if rest and not rest[0].startswith("-"):
        model = rest[0]
        rest = rest[1:]
    if not model:
        die("Model repo not found in the recipe.")

    drop = {"--host", "--port", "--served-model-name", "--distributed-executor-backend"}
    args, skip = [], False
    for t in rest:
        if skip:
            skip = False
            continue
        key = t.split("=", 1)[0]
        if key in drop:
            skip = "=" not in t
            continue
        args.append(t)
    unresolved = sorted({t for t in args if re.search(r"\{[A-Za-z_]+\}", t)})

    image = r.get("container") or "vllm-node"
    build_args = r.get("build_args") or []
    if isinstance(build_args, str):
        build_args = shlex.split(build_args)
    source = "eugr" if str(image).startswith("vllm-node") else "pull"

    data = {
        "id": mid,
        "name": name or r.get("name") or mid,
        "description": r.get("description", ""),
        "engine": "vllm",
        "hf_repo": model,
        "image": image,
        "image_source": source,
        "image_build_args": build_args,
        "source": f"eugr recipe {Path(path).name}",
        "aliases": [],
        "env": {k: render(v) for k, v in (r.get("env") or {}).items()},
        "mods": [Path(str(x)).name for x in (r.get("mods") or [])],
        "args": arg_lines(args),
    }
    if not data["mods"]:
        del data["mods"]
    out = CATALOG / f"{mid}.yaml"
    out.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000))
    print(out)
    if "cluster" in Path(path).name:
        warn("Cluster recipe: switched to -tp 1 for a single Spark – memory may not be sufficient.")
    if data.get("mods"):
        warn("Recipe uses mods (" + ", ".join(data["mods"]) + ") – they run inside the container at start.")
    if unresolved:
        warn("Unresolved placeholders, please check the file: " + ", ".join(unresolved))


def new_model(a):
    if not ID_RE.match(a.id):
        die("Invalid ID (allowed: a-z 0-9 . _ -)")
    out = CATALOG / f"{a.id}.yaml"
    if out.exists() and not a.force:
        die(f"{out.name} already exists")
    data = {
        "id": a.id,
        "name": a.name or a.id,
        "description": a.description or "",
        "engine": a.engine,
        "hf_repo": a.hf_repo,
    }
    if a.size_gb:
        data["size_gb"] = a.size_gb
    if a.engine == "vllm":
        data.update({
            "image": a.image,
            "image_source": a.image_source,
            "image_build_args": shlex.split(a.build_args or ""),
            "env": dict(kv.split("=", 1) for kv in (a.env or [])),
        })
    else:
        data["gguf_include"] = a.include or []
        data["vision"] = bool(a.vision)
    data["aliases"] = [x for x in (a.aliases or "").replace(",", " ").split() if x]
    data["args"] = arg_lines(shlex.split(a.args or ""))
    out.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=1000))
    print(out)


# -------------------------------------------------------------------- CLI

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("get", help="read a setting")
    g.add_argument("key")
    st = sub.add_parser("set", help="set a setting (YAML value)")
    st.add_argument("key")
    st.add_argument("value")
    sub.add_parser("init-settings", help="create state/settings.yaml if missing")

    sub.add_parser("models", help="catalog as TSV: id engine size downloaded enabled image name")
    ms = sub.add_parser("model-shell", help="model fields as shell variables")
    ms.add_argument("id")

    sub.add_parser("enabled", help="enabled models")
    en = sub.add_parser("enable")
    en.add_argument("ids", nargs="+")
    di = sub.add_parser("disable")
    di.add_argument("ids", nargs="+")

    sub.add_parser("keys", help="API keys as TSV: id name created")
    ua = sub.add_parser("key-add", help="new API key with any name (person, agent, app)")
    ua.add_argument("name")
    ua.add_argument("--key", help="import an existing key (migration)")
    ur = sub.add_parser("key-remove")
    ur.add_argument("slug")
    urot = sub.add_parser("key-rotate")
    urot.add_argument("slug")
    uk = sub.add_parser("key-get")
    uk.add_argument("slug", nargs="?")

    gc = sub.add_parser("genconfig")
    gc.add_argument("out")
    gc.add_argument("--allow-open", action="store_true")

    fr = sub.add_parser("from-recipe")
    fr.add_argument("recipe")
    fr.add_argument("id")
    fr.add_argument("--name")

    nm = sub.add_parser("new-model")
    nm.add_argument("--id", required=True)
    nm.add_argument("--name")
    nm.add_argument("--description")
    nm.add_argument("--engine", choices=["vllm", "llamacpp"], required=True)
    nm.add_argument("--hf-repo", required=True)
    nm.add_argument("--image", default="vllm-node")
    nm.add_argument("--image-source", choices=["eugr", "pull"], default="eugr")
    nm.add_argument("--build-args", default="")
    nm.add_argument("--env", action="append")
    nm.add_argument("--include", action="append")
    nm.add_argument("--vision", action="store_true")
    nm.add_argument("--aliases", default="")
    nm.add_argument("--args", default="")
    nm.add_argument("--size-gb", type=int)
    nm.add_argument("--force", action="store_true")

    a = p.parse_args()

    if a.cmd == "get":
        v = load_settings().get(a.key, "")
        print(" ".join(map(str, v)) if isinstance(v, list) else v)
    elif a.cmd == "set":
        s = load_settings()
        s[a.key] = yaml.safe_load(a.value)
        save_settings(s)
    elif a.cmd == "init-settings":
        if not SETTINGS.exists():
            save_settings(load_settings())
            print(f"{SETTINGS} angelegt")
    elif a.cmd == "models":
        s = load_settings()
        en = enabled_ids()
        for mid, m in load_models().items():
            print("\t".join([
                mid, m["engine"], str(m.get("size_gb", "?")),
                "yes" if is_downloaded(s, m) else "no",
                "yes" if mid in en else "no",
                m.get("image", "-") if m["engine"] == "vllm" else "llama.cpp",
                m.get("name", mid),
            ]))
    elif a.cmd == "model-shell":
        m = load_models().get(a.id) or die(f"Model '{a.id}' not in catalog")
        fields = {
            "M_ID": m["id"], "M_NAME": m.get("name", m["id"]), "M_ENGINE": m["engine"],
            "M_HF_REPO": m["hf_repo"], "M_SIZE": m.get("size_gb", "?"),
            "M_IMAGE": m.get("image", ""), "M_IMAGE_SOURCE": m.get("image_source", "eugr"),
            "M_BUILD_ARGS": " ".join(m.get("image_build_args") or []),
            "M_INCLUDE": "\n".join(m.get("gguf_include") or []),
            "M_EXCLUDE": "\n".join(m.get("hf_exclude") or []),
            "M_FILE": m["_file"],
        }
        for k, v in fields.items():
            print(f"{k}={shlex.quote(str(v))}")
    elif a.cmd == "enabled":
        print("\n".join(enabled_ids()))
    elif a.cmd == "enable":
        save_enabled(enabled_ids() + a.ids)
    elif a.cmd == "disable":
        save_enabled([i for i in enabled_ids() if i not in a.ids])
    elif a.cmd == "keys":
        for u in load_keys():
            print(f"{u['slug']}\t{u['name']}\t{u['created']}")
    elif a.cmd == "key-add":
        users = load_keys()
        slug = slugify(a.name)
        if not slug:
            die("Name does not produce a valid ID")
        if any(u["slug"] == slug for u in users):
            die(f"Key '{slug}' already exists")
        key = a.key or new_key()
        users.append({"slug": slug, "name": a.name.strip(), "key": key,
                      "created": f"{datetime.date.today()}"})
        save_keys(users)
        print(f"{slug}\t{key}")
    elif a.cmd == "key-remove":
        users = load_keys()
        if not any(u["slug"] == a.slug for u in users):
            die(f"Key '{a.slug}' not found")
        if len(users) == 1:
            die("This is the last key – without keys the API would be open. Create a new one first.")
        save_keys([u for u in users if u["slug"] != a.slug])
    elif a.cmd == "key-rotate":
        users = load_keys()
        for u in users:
            if u["slug"] == a.slug:
                u["key"] = new_key()
                save_keys(users)
                print(u["key"])
                break
        else:
            die(f"Key '{a.slug}' not found")
    elif a.cmd == "key-get":
        users = load_keys()
        if not users:
            die("no API keys created")
        u = next((u for u in users if u["slug"] == a.slug), None) if a.slug else users[0]
        if not u:
            die(f"Key '{a.slug}' not found")
        print(u["key"])
    elif a.cmd == "genconfig":
        genconfig(a.out, a.allow_open)
    elif a.cmd == "from-recipe":
        if not ID_RE.match(a.id):
            die("Invalid ID (allowed: a-z 0-9 . _ -)")
        from_recipe(a.recipe, a.id, a.name)
    elif a.cmd == "new-model":
        new_model(a)


if __name__ == "__main__":
    main()
