#!/usr/bin/env python3
"""Manage MultiWorlds Launcher mods-catalog.json via Modrinth API."""

import argparse
import io
import json
import os
import re
import sys
import urllib.request
import zipfile
from pathlib import Path
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
CATALOG_PATH = REPO_ROOT / "mods-catalog.json"
ICONS_DIR = REPO_ROOT / "icons"
RAW_BASE = "https://raw.githubusercontent.com/Kouqqu/multiworlds-catalog/main"
USER_AGENT = "MultiWorldsCatalogBot/1.0 (https://github.com/Kouqqu/multiworlds-catalog)"

# Project IDs already bundled in the base packs (no need to add as auto-dependencies)
BUNDLED_DEPS = {
    "uprise": {
        "P7dR8mSH",  # fabric-api
    },
    "hiland": {
        "1eAoo2KR",  # yet_another_config_lib_v3
        "9s6osm5g",  # cloth-config
        "AANobbMI",  # sodium
        "YL57xq9U",  # iris
        "uXXizFIs",  # ferritecore
    },
}

PROFILE_TARGETS = {
    "uprise": {"mc": "26.3", "loader": "fabric", "suffix": "", "iris_id": "iris"},
    "hiland": {"mc": "1.21.1", "loader": "neoforge", "suffix": "-nf", "iris_id": "iris-nf"},
}

CATEGORY_STYLE = {
    "Оптимизация": ("#34D399", "M 13,2 L 4,14 H 11 L 10,22 L 20,10 H 13 Z"),
    "Графика": ("#F472D0", "M 12,3 L 21,19 H 3 Z M 12,9 L 16.5,17 H 7.5 Z"),
    "Звук и камера": ("#38BDF8", "M 3,7 A 2,2 0 0 1 5,5 H 14 A 2,2 0 0 1 16,7 V 17 A 2,2 0 0 1 14,19 H 5 A 2,2 0 0 1 3,17 Z M 16,10 L 21,7 V 17 L 16,14 Z"),
    "Утилиты": ("#A855F7", "M 12,3 L 20,7.5 L 12,12 L 4,7.5 Z M 4,12 L 12,16.5 L 20,12"),
}


def api_get_json(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as res:
        return json.loads(res.read().decode("utf-8"))


def download_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as res:
        return res.read()


def parse_slug(raw: str) -> str:
    raw = raw.strip().rstrip("/")
    m = re.search(r"modrinth\.com/(?:mod|shader|plugin|resourcepack|datapack|project)/([^/?#]+)", raw, re.I)
    if m:
        return m.group(1)
    return raw.split("/")[-1]


def pick_primary_file(version_obj: dict) -> dict:
    for f in version_obj.get("files", []):
        if f.get("primary"):
            return f
    return version_obj["files"][0]


def find_compatible_version(slug_or_id: str, profile: str, is_shader: bool):
    versions = api_get_json(f"https://api.modrinth.com/v2/project/{slug_or_id}/version")
    if is_shader:
        for v in versions:
            loaders = [l.lower() for l in v.get("loaders", [])]
            if "iris" in loaders or "optifine" in loaders or not loaders:
                return v
        return versions[0] if versions else None

    target = PROFILE_TARGETS[profile]
    mc_ver = target["mc"]
    loader = target["loader"]
    for v in versions:
        gvs = v.get("game_versions", [])
        loaders = [l.lower() for l in v.get("loaders", [])]
        if mc_ver in gvs and loader in loaders:
            return v
    return None


def save_icon_png(slug: str, icon_url: str | None) -> str | None:
    if not icon_url:
        return None
    ICONS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = ICONS_DIR / f"{slug}.png"
    try:
        raw = download_bytes(icon_url)
        img = Image.open(io.BytesIO(raw)).convert("RGBA")
        if max(img.size) > 128:
            img.thumbnail((128, 128))
        img.save(out_path, "PNG")
        return f"{RAW_BASE}/icons/{slug}.png"
    except Exception as exc:
        print(f"Warning: could not download icon for {slug}: {exc}", file=sys.stderr)
        return None


def extract_fabric_mod_ids_from_url(download_url: str) -> list[str]:
    """Download a Fabric JAR in memory and extract all fabric.mod.json IDs (including nested JiJ)."""
    def read_ids(zf: zipfile.ZipFile) -> set[str]:
        found = set()
        if "fabric.mod.json" in zf.namelist():
            try:
                meta = json.loads(zf.read("fabric.mod.json").decode("utf-8", errors="ignore"))
                if isinstance(meta.get("id"), str) and meta["id"].strip():
                    found.add(meta["id"].strip().lower())
                for prov in meta.get("provides", []) or []:
                    if isinstance(prov, str) and prov.strip():
                        found.add(prov.strip().lower())
            except Exception:
                pass
        for name in zf.namelist():
            if name.startswith("META-INF/jars/") and name.endswith(".jar"):
                try:
                    with zipfile.ZipFile(io.BytesIO(zf.read(name))) as inner:
                        found.update(read_ids(inner))
                except Exception:
                    pass
        return found

    try:
        raw = download_bytes(download_url)
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            return sorted(read_ids(zf))
    except Exception as exc:
        print(f"Warning: could not extract Fabric modIds from {download_url}: {exc}", file=sys.stderr)
        return []


def upsert_entry(entries: list, entry: dict):
    for i, existing in enumerate(entries):
        if existing.get("id", "").lower() == entry["id"].lower():
            entries[i] = entry
            return
    if entry.get("isHiddenLibrary"):
        entries.append(entry)
    else:
        idx = next((i for i, m in enumerate(entries) if m.get("isHiddenLibrary")), len(entries))
        entries.insert(idx, entry)


def ensure_hidden_dep(dep_project_id: str, profile: str, entries: list) -> str | None:
    if dep_project_id in BUNDLED_DEPS[profile]:
        return None
    proj = api_get_json(f"https://api.modrinth.com/v2/project/{dep_project_id}")
    slug = proj["slug"]
    suffix = PROFILE_TARGETS[profile]["suffix"]
    entry_id = f"{slug}{suffix}"

    if any(e.get("id", "").lower() == entry_id.lower() for e in entries):
        return entry_id

    ver = find_compatible_version(dep_project_id, profile, is_shader=False)
    if not ver:
        print(f"Warning: dependency {slug} ({dep_project_id}) has no version for {profile}", file=sys.stderr)
        return None

    f = pick_primary_file(ver)
    dep_entry = {
        "id": entry_id,
        "name": proj["title"],
        "version": ver["version_number"],
        "category": "Оптимизация",
        "description": "Библиотека-зависимость для модов.",
        "fileName": f["filename"],
        "downloadUrl": f["url"],
        "sizeBytes": int(f["size"]),
        "sha512": f["hashes"]["sha512"],
        "isHiddenLibrary": True,
        "iconPathData": "M 12,3 L 20,7.5 L 12,12 L 4,7.5 Z",
        "accentHex": "#A855F7",
    }
    if profile == "uprise":
        mod_ids = extract_fabric_mod_ids_from_url(f["url"])
        if mod_ids:
            dep_entry["modIds"] = mod_ids
    upsert_entry(entries, dep_entry)
    print(f"  + Added hidden dependency: {entry_id} ({ver['version_number']})")
    return entry_id


def cmd_add(args):
    slug = parse_slug(args.url)
    proj = api_get_json(f"https://api.modrinth.com/v2/project/{slug}")
    is_shader = proj.get("project_type") == "shader"
    title = proj["title"].strip()
    description = (args.description or "").strip() or proj.get("description", "").strip()
    category = "Графика" if is_shader else args.category
    accent, icon_path_data = CATEGORY_STYLE.get(category, ("#A855F7", "M 12,3 L 20,7.5 L 12,12 L 4,7.5 Z"))
    icon_url = save_icon_png(slug, proj.get("icon_url"))

    with open(CATALOG_PATH, encoding="utf-8") as fp:
        catalog = json.load(fp)

    profiles = ["uprise", "hiland"] if args.profile == "both" else [args.profile]
    added_any = False

    for profile in profiles:
        ver = find_compatible_version(slug, profile, is_shader=is_shader)
        if not ver:
            print(f"Skipped {profile}: no compatible version for {slug}")
            continue

        f = pick_primary_file(ver)
        suffix = "-hl" if (is_shader and profile == "hiland") else PROFILE_TARGETS[profile]["suffix"]
        entry_id = f"{slug}{suffix}"
        entries = catalog.setdefault(profile, [])

        req_ids = []
        if is_shader:
            req_ids.append(PROFILE_TARGETS[profile]["iris_id"])
        else:
            for dep in ver.get("dependencies", []):
                if dep.get("dependency_type") == "required" and dep.get("project_id"):
                    dep_id = ensure_hidden_dep(dep["project_id"], profile, entries)
                    if dep_id:
                        req_ids.append(dep_id)

        entry = {
            "id": entry_id,
            "name": title,
            "version": ver["version_number"],
            "category": category,
            "description": description,
            "fileName": f["filename"],
            "downloadUrl": f["url"],
            "sizeBytes": int(f["size"]),
            "sha512": f["hashes"]["sha512"],
            "isBuiltIn": False,
            "isShader": is_shader,
            "iconPathData": icon_path_data,
            "accentHex": accent,
        }
        if icon_url:
            entry["iconUrl"] = icon_url
        if profile == "uprise" and not is_shader:
            mod_ids = extract_fabric_mod_ids_from_url(f["url"])
            if mod_ids:
                entry["modIds"] = mod_ids
        if len(req_ids) == 1:
            entry["requiresModId"] = req_ids[0]
        elif len(req_ids) > 1:
            entry["requiresModIds"] = req_ids

        upsert_entry(entries, entry)
        added_any = True
        print(f"Added {title} ({ver['version_number']}) to {profile} as {entry_id}")

    if not added_any:
        print(f"ERROR: No compatible version found for '{slug}' in {profiles}", file=sys.stderr)
        sys.exit(1)

    with open(CATALOG_PATH, "w", encoding="utf-8") as fp:
        json.dump(catalog, fp, ensure_ascii=False, indent=2)
        fp.write("\n")


def cmd_remove(args):
    query = args.query.strip().lower()
    if not query:
        print("ERROR: Empty query", file=sys.stderr)
        sys.exit(1)

    with open(CATALOG_PATH, encoding="utf-8") as fp:
        catalog = json.load(fp)

    profiles = ["uprise", "hiland"] if args.profile == "both" else [args.profile]
    removed = []

    for profile in profiles:
        entries = catalog.get(profile, [])
        kept = []
        for e in entries:
            if e.get("isBuiltIn"):
                kept.append(e)
                continue
            eid = e.get("id", "").lower()
            ename = e.get("name", "").lower()
            if eid == query or ename == query or eid.startswith(query + "-"):
                removed.append(f"{profile}:{e.get('id')}")
            else:
                kept.append(e)
        catalog[profile] = kept

    if not removed:
        print(f"ERROR: Mod matching '{args.query}' not found in {profiles}", file=sys.stderr)
        sys.exit(1)

    with open(CATALOG_PATH, "w", encoding="utf-8") as fp:
        json.dump(catalog, fp, ensure_ascii=False, indent=2)
        fp.write("\n")
    print("Removed:", ", ".join(removed))


def cmd_edit(args):
    query = args.query.strip().lower()
    if not query:
        print("ERROR: Empty query", file=sys.stderr)
        sys.exit(1)

    with open(CATALOG_PATH, encoding="utf-8") as fp:
        catalog = json.load(fp)

    profiles = ["uprise", "hiland"] if args.profile == "both" else [args.profile]
    edited = []

    for profile in profiles:
        for e in catalog.get(profile, []):
            eid = e.get("id", "").lower()
            ename = e.get("name", "").lower()
            if eid == query or ename == query or eid.startswith(query + "-"):
                if args.category and args.category != "(не менять)":
                    e["category"] = args.category
                    accent, _ = CATEGORY_STYLE.get(args.category, (e.get("accentHex", "#A855F7"), ""))
                    e["accentHex"] = accent
                if args.name and args.name.strip():
                    e["name"] = args.name.strip()
                if args.description and args.description.strip():
                    e["description"] = args.description.strip()
                edited.append(f"{profile}:{e.get('id')}")

    if not edited:
        print(f"ERROR: Mod matching '{args.query}' not found in {profiles}", file=sys.stderr)
        sys.exit(1)

    with open(CATALOG_PATH, "w", encoding="utf-8") as fp:
        json.dump(catalog, fp, ensure_ascii=False, indent=2)
        fp.write("\n")
    print("Edited:", ", ".join(edited))


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add")
    p_add.add_argument("--url", required=True)
    p_add.add_argument("--profile", choices=["hiland", "uprise", "both"], default="hiland")
    p_add.add_argument("--category", choices=["Утилиты", "Графика", "Оптимизация", "Звук и камера"], default="Утилиты")
    p_add.add_argument("--description", default="")

    p_rm = sub.add_parser("remove")
    p_rm.add_argument("--query", required=True)
    p_rm.add_argument("--profile", choices=["both", "hiland", "uprise"], default="both")

    p_edit = sub.add_parser("edit")
    p_edit.add_argument("--query", required=True)
    p_edit.add_argument("--profile", choices=["both", "hiland", "uprise"], default="both")
    p_edit.add_argument("--category", default="(не менять)")
    p_edit.add_argument("--name", default="")
    p_edit.add_argument("--description", default="")

    args = parser.parse_args()
    if args.cmd == "add":
        cmd_add(args)
    elif args.cmd == "edit":
        cmd_edit(args)
    else:
        cmd_remove(args)


if __name__ == "__main__":
    main()
