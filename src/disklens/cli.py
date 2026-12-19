"""DiskLens command-line interface (contract: docs/architecture.md §4.10).

All commands accept ``--json`` for machine readable output on stdout; human
readable progress and diagnostics always go to stderr so stdout stays clean.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
import unicodedata
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__, paths


# --------------------------------------------------------------------------- errors
class CliError(Exception):
    """A user-facing failure with an explicit process exit code."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = int(code)


# --------------------------------------------------------------------------- formatting
def human_bytes(n: int | float | None) -> str:
    """Format a byte count as B/KB/MB/GB/TB (1 decimal for KB and above)."""
    if n is None:
        return "-"
    try:
        v = float(n)
    except (TypeError, ValueError):
        return str(n)
    sign = "-" if v < 0 else ""
    v = abs(v)
    unit = "B"
    for u in ("KB", "MB", "GB", "TB"):
        if v < 1024:
            break
        v /= 1024
        unit = u
    if unit == "B":
        return f"{sign}{int(round(v))} B"
    return f"{sign}{v:.1f} {unit}"


def _signed_bytes(n: int | float | None) -> str:
    try:
        v = int(n or 0)
    except (TypeError, ValueError):
        return str(n)
    if v > 0:
        return "+" + human_bytes(v)
    return human_bytes(v)


def _disp_width(text: str) -> int:
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _pad(text: str, width: int, align: str = "l") -> str:
    pad = max(0, width - _disp_width(text))
    if align == "r":
        return " " * pad + text
    if align == "c":
        left = pad // 2
        return " " * left + text + " " * (pad - left)
    return text + " " * pad


def _cell(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v).replace("\r", " ").replace("\n", " ")


def _table(headers: list[str], rows: list[list[Any]], aligns: str | None = None) -> str:
    """Plain-text table using f-strings only (no external dependencies)."""
    sh = [_cell(h) for h in headers]
    srows = [[_cell(c) for c in r] for r in rows]
    ncol = len(sh)
    if aligns is None or len(aligns) < ncol:
        aligns = (aligns or "") + "l" * ncol
    widths = []
    for i in range(ncol):
        w = max([_disp_width(sh[i])] + [_disp_width(r[i]) for r in srows if i < len(r)])
        widths.append(w)
    lines = ["  ".join(_pad(sh[i], widths[i], "l") for i in range(ncol)).rstrip()]
    lines.append("  ".join("-" * widths[i] for i in range(ncol)))
    for r in srows:
        cells = [r[i] if i < len(r) else "" for i in range(ncol)]
        lines.append("  ".join(_pad(cells[i], widths[i], aligns[i]) for i in range(ncol)).rstrip())
    return "\n".join(lines)


def _emit_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def _to_plain(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    return obj


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _fmt_ns(mtime_ns: Any) -> str:
    if not mtime_ns:
        return "-"
    try:
        return datetime.fromtimestamp(int(mtime_ns) / 1_000_000_000).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError, TypeError):
        return str(mtime_ns)


def _first_present(d: dict, keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


# --------------------------------------------------------------------------- store helpers
def _db_path(args: argparse.Namespace) -> str:
    db = getattr(args, "db", None)
    if db:
        return str(db)
    return str(paths.default_db_path())


def _open_store(args: argparse.Namespace):
    from .core.db import Store

    return Store(_db_path(args))


def _require_snapshot(store, snapshot_id: int) -> int:
    sid = int(snapshot_id)
    if store.get_snapshot(sid) is None:
        raise CliError(f"未找到快照 #{sid}（可用 `disklens snapshots` 查看已有快照）", 1)
    return sid


def _latest_dup_run(store):
    """Build a DupRun from the newest stored duplicate run (or None)."""
    from .core.models import DupRun

    runs = store.list_duplicate_runs()
    if not runs:
        return None
    info = runs[0]
    run_id = info.get("run_id")
    if not run_id:
        return None
    raw_scope = info.get("scope")
    scope: list[str] = []
    if isinstance(raw_scope, list):
        scope = [str(s) for s in raw_scope]
    elif isinstance(raw_scope, str) and raw_scope.strip():
        try:
            parsed = json.loads(raw_scope)
            if isinstance(parsed, list):
                scope = [str(s) for s in parsed]
            elif isinstance(parsed, str):
                scope = [parsed]
        except (ValueError, TypeError):
            scope = [raw_scope]
    groups = store.list_duplicate_groups(run_id)
    return DupRun(
        run_id=run_id,
        scope=scope,
        groups=groups,
        created_at=info.get("created_at") or "",
    )


def _build_candidates(store, sid: int, include_stat: bool):
    from .decide.candidates import build_candidates
    from .kb.loader import load_active_rules

    rules = load_active_rules(paths.app_data_dir())
    dup_run = _latest_dup_run(store)
    cands = build_candidates(store, sid, rules, dup_run, include_stat=include_stat)
    return list(cands), rules, dup_run


# --------------------------------------------------------------------------- scan
def _cmd_scan(args: argparse.Namespace) -> int:
    from .core.scan import scan

    store = _open_store(args)
    state = {"printed": False, "t": time.monotonic(), "files": 0}

    def progress(p: Any) -> None:
        now = time.monotonic()
        files = int(getattr(p, "files", 0) or 0)
        if now - state["t"] < 1.0 and files - state["files"] < 100_000:
            return
        state["t"] = now
        state["files"] = files
        dirs = int(getattr(p, "dirs", 0) or 0)
        byt = getattr(p, "bytes", 0) or 0
        cur = str(getattr(p, "current_path", "") or "")
        if len(cur) > 48:
            cur = "…" + cur[-47:]
        state["printed"] = True
        print(
            f"已扫描 {files} 文件 · {dirs} 目录 · {human_bytes(byt)}  {cur}",
            file=sys.stderr,
            end="\r",
            flush=True,
        )

    try:
        result = scan(store, args.root, progress=progress)
    finally:
        if state["printed"]:
            print(file=sys.stderr)
        store.close()

    data = _to_plain(result)
    if not isinstance(data, dict):
        data = {"result": data}
    if args.json:
        _emit_json(data)
    else:
        print(
            f"扫描完成：快照 #{data.get('snapshot_id')} · {data.get('files')} 文件 · {data.get('dirs')} 目录 · "
            f"逻辑大小 {human_bytes(data.get('logical_bytes'))} · 唯一占用 {human_bytes(data.get('unique_bytes'))} · "
            f"错误 {data.get('errors')} · 用时 {float(data.get('duration_s') or 0.0):.2f} 秒 · 状态 {data.get('status')}"
        )
    return 1 if data.get("status") == "failed" else 0


# --------------------------------------------------------------------------- snapshots
def _cmd_snapshots(args: argparse.Namespace) -> int:
    store = _open_store(args)
    try:
        rows = store.list_snapshots(args.volume)
    finally:
        store.close()
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        print("暂无快照。")
        return 0
    headers = ["ID", "状态", "卷", "根路径", "开始时间", "文件", "目录", "逻辑大小", "唯一占用", "错误"]
    table_rows = [
        [
            r.get("id"), r.get("status"), r.get("volume_key"), r.get("root_path"), r.get("started_at"),
            r.get("total_files"), r.get("total_dirs"), human_bytes(r.get("logical_bytes") or 0),
            human_bytes(r.get("unique_bytes") or 0), r.get("error_count"),
        ]
        for r in rows
    ]
    print(_table(headers, table_rows, "rllllrrrrr"))
    return 0


# --------------------------------------------------------------------------- top
def _cmd_top(args: argparse.Namespace) -> int:
    from .core import aggregate

    store = _open_store(args)
    try:
        sid = _require_snapshot(store, args.snapshot_id)
        rows = aggregate.top_files(store, sid, limit=args.limit, min_bytes=args.min_bytes)
    finally:
        store.close()
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        print(f"快照 #{sid}：没有符合条件的文件（最小 {human_bytes(args.min_bytes)}）。")
        return 0
    table_rows = [
        [
            human_bytes(r.get("charge_bytes", r.get("logical_bytes", 0))),
            human_bytes(r.get("logical_bytes", 0)),
            r.get("rel_path", ""),
        ]
        for r in rows
    ]
    print(_table(["计入大小", "逻辑大小", "路径"], table_rows, "rrl"))
    print(f"共 {len(rows)} 项（快照 #{sid} · 上限 {args.limit} · 最小 {human_bytes(args.min_bytes)}）")
    return 0


# --------------------------------------------------------------------------- tree
def _print_tree(node: dict, root_label: str) -> None:
    def walk(n: dict, level: int) -> None:
        rel = n.get("rel_path")
        if n.get("aggregated"):
            label = str(n.get("name") or "其他")
        elif rel:
            label = str(rel)
        else:
            label = root_label or str(n.get("name") or "/")
        print(f"{'  ' * level}{human_bytes(n.get('bytes') or 0):>10}  {label}")
        for child in n.get("children") or []:
            if isinstance(child, dict):
                walk(child, level + 1)

    walk(node, 0)


def _cmd_tree(args: argparse.Namespace) -> int:
    from .core import aggregate

    if args.depth < 0:
        raise CliError("--depth 必须是非负整数", 2)
    store = _open_store(args)
    try:
        sid = _require_snapshot(store, args.snapshot_id)
        snap = store.get_snapshot(sid) or {}
        rel = (args.rel or "").strip().replace("\\", "/").strip("/")
        if rel == ".":
            rel = ""
        if rel and aggregate.get_entry(store, sid, rel) is None:
            raise CliError(f"快照 #{sid} 中未找到路径：{args.rel}", 1)
        try:
            node = aggregate.treemap(store, sid, rel_path=rel, max_depth=args.depth)
        except ValueError as exc:
            raise CliError(str(exc), 1) from exc
    finally:
        store.close()
    if args.json:
        _emit_json(node)
        return 0
    if not isinstance(node, dict):
        raise CliError("treemap 返回了非预期结构", 1)
    _print_tree(node, str(snap.get("root_path") or ""))
    return 0


# --------------------------------------------------------------------------- diff
def _cmd_diff(args: argparse.Namespace) -> int:
    from .core.diff import diff_snapshots

    store = _open_store(args)
    try:
        a = _require_snapshot(store, args.a)
        b = _require_snapshot(store, args.b)
        try:
            d = diff_snapshots(store, a, b, limit=args.limit)
        except ValueError as exc:
            raise CliError(str(exc), 1) from exc
    finally:
        store.close()
    if args.json:
        _emit_json(d)
        return 0

    a_snap = d.get("a") or {}
    b_snap = d.get("b") or {}
    print(f"快照 #{a_snap.get('id', a)} → #{b_snap.get('id', b)}")
    print(f"  唯一占用：{human_bytes(a_snap.get('unique_bytes') or 0)} → {human_bytes(b_snap.get('unique_bytes') or 0)}"
          f"（净变化 {_signed_bytes(d.get('delta_bytes'))}）")
    print(f"  新增 {_signed_bytes(d.get('added_bytes'))} · 删除 {_signed_bytes(-int(d.get('removed_bytes') or 0))} · "
          f"增长 {_signed_bytes(d.get('grew_bytes'))} · 缩小 {_signed_bytes(-int(d.get('shrank_bytes') or 0))}")

    grew_dirs = d.get("grew_dirs") or []
    print("\n增长最大的目录：")
    if grew_dirs:
        rows = [[r.get("rel_path", ""), human_bytes(r.get("before") or 0), human_bytes(r.get("after") or 0),
                 _signed_bytes(r.get("delta"))] for r in grew_dirs]
        print(_table(["目录", "之前", "之后", "增量"], rows, "lrrr"))
    else:
        print("  （无）")

    grew_files = d.get("grew_files") or []
    print("\n增长最大的文件：")
    if grew_files:
        rows = [[r.get("rel_path", ""), human_bytes(r.get("before") or 0), human_bytes(r.get("after") or 0),
                 _signed_bytes(r.get("delta"))] for r in grew_files]
        print(_table(["文件", "之前", "之后", "增量"], rows, "lrrr"))
    else:
        print("  （无）")

    added_files = d.get("added_files") or []
    print("\n新增文件：")
    if added_files:
        rows = [[r.get("rel_path", ""), human_bytes(r.get("bytes") or 0), _fmt_ns(r.get("mtime_ns"))] for r in added_files]
        print(_table(["文件", "大小", "修改时间"], rows, "lrl"))
    else:
        print("  （无）")

    removed_files = d.get("removed_files") or []
    print("\n删除的文件：")
    if removed_files:
        rows = [[r.get("rel_path", ""), human_bytes(r.get("bytes") or 0)] for r in removed_files]
        print(_table(["文件", "大小"], rows, "lr"))
    else:
        print("  （无）")

    top_dirs = d.get("top_dirs") or []
    print("\n顶层目录变化：")
    if top_dirs:
        rows = [[r.get("name", ""), human_bytes(r.get("before") or 0), human_bytes(r.get("after") or 0),
                 _signed_bytes(r.get("delta"))] for r in top_dirs]
        print(_table(["顶层目录", "之前", "之后", "增量"], rows, "lrrr"))
    else:
        print("  （无）")
    return 0


# --------------------------------------------------------------------------- dupes
def _cmd_dupes(args: argparse.Namespace) -> int:
    from .engines.czkawka import CzkawkaEngine

    store = _open_store(args)
    state = {"printed": False, "t": time.monotonic()}
    try:
        engine = CzkawkaEngine()
        st = engine.status()
        if not st.available:
            note = st.note or "未找到 czkawka_cli.exe（可用 `disklens engines` 查看）"
            raise CliError(f"查重引擎不可用：{note}", 1)

        def progress(msg: Any) -> None:
            now = time.monotonic()
            if now - state["t"] < 0.5:
                return
            state["t"] = now
            text = str(msg).replace("\r", " ").replace("\n", " ").strip()
            if text:
                state["printed"] = True
                print(f"查重中：{text}", file=sys.stderr, end="\r", flush=True)

        try:
            run = engine.find_duplicates(list(args.roots), min_size_bytes=args.min_size, progress=progress)
        finally:
            if state["printed"]:
                print(file=sys.stderr)
        store.save_duplicate_groups(run)
    finally:
        store.close()

    groups = list(run.groups)
    payload = {
        "run_id": run.run_id,
        "scope": list(run.scope),
        "created_at": run.created_at,
        "total_reclaimable": run.total_reclaimable,
        "groups": [
            {
                "digest": g.digest,
                "size_bytes": g.size_bytes,
                "reclaimable_bytes": g.reclaimable_bytes,
                "files": [f.path for f in g.files],
            }
            for g in groups
        ],
    }
    if args.json:
        _emit_json(payload)
        return 0
    print(f"查重完成：运行 {run.run_id} · 范围 {len(list(run.scope))} 个根 · 共 {len(groups)} 组 · "
          f"可释放 {human_bytes(run.total_reclaimable)}")
    for i, g in enumerate(groups, 1):
        print(f"  #{i}  {human_bytes(g.size_bytes)} × {len(g.files)} 份 · 可释放 {human_bytes(g.reclaimable_bytes)} · "
              f"摘要 {str(g.digest)[:12]}")
        for f in g.files:
            print(f"      {f.path}")
    return 0


# --------------------------------------------------------------------------- rules
def _cmd_rules_list(args: argparse.Namespace) -> int:
    from .kb.loader import load_active_rules
    from .kb.schema import rule_to_dict

    rules = load_active_rules(paths.app_data_dir())
    if args.json:
        out = []
        for r in rules:
            try:
                out.append(rule_to_dict(r))
            except Exception:
                out.append(_to_plain(r))
        _emit_json(out)
        return 0
    if not rules:
        print("规则库为空。")
        return 0
    rows = [[r.id, r.software_name, r.title, r.risk, r.cleanup_method, r.confidence, len(r.patterns or [])] for r in rules]
    print(_table(["ID", "软件", "标题", "风险", "清理方式", "置信度", "模式数"], rows))
    print(f"共 {len(rules)} 条规则（内置 + 用户规则，同 ID 用户规则覆盖内置）")
    return 0


def _validate_one_rule(schema_mod, raw: Any, prefix: str = "") -> list[str]:
    label = f"{prefix}: " if prefix else ""
    if not isinstance(raw, dict):
        return [f"{label}规则必须是 JSON 对象"]
    try:
        errs = list(schema_mod.validate_rule(raw) or [])
    except Exception as exc:  # validator crashed on malformed input
        return [f"{label}校验异常：{exc}"]
    out = [f"{label}{e}" for e in errs]
    if not errs:
        try:
            schema_mod.rule_from_dict(raw)
        except Exception as exc:
            out.append(f"{label}无法构造规则：{exc}")
    return out


def _cmd_rules_validate(args: argparse.Namespace) -> int:
    from .kb import schema as kb_schema

    path = Path(args.file)
    errors: list[str] = []
    kind = "rule"
    count = 0
    doc: Any = None

    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        errors.append(f"无法读取文件：{exc}")
    else:
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            errors.append(f"JSON 解析失败：{exc}")

    if not errors:
        def _check_pack(rules_list: list[Any], prefix: str) -> None:
            nonlocal count
            count = len(rules_list)
            seen: dict[str, int] = {}
            for i, raw in enumerate(rules_list):
                label = f"{prefix}[{i}]"
                errors.extend(_validate_one_rule(kb_schema, raw, label))
                rid = raw.get("id") if isinstance(raw, dict) else None
                if isinstance(rid, str) and rid:
                    if rid in seen:
                        errors.append(f"{label}: 重复的规则 id {rid!r}（已在 {prefix}[{seen[rid]}] 出现）")
                    else:
                        seen[rid] = i

        if isinstance(doc, dict) and "rules" in doc:
            kind = "pack"
            rules_list = doc.get("rules")
            if not isinstance(rules_list, list):
                errors.append("rules 字段必须是数组")
            elif not rules_list:
                errors.append("规则包为空（rules 为空数组）")
            else:
                _check_pack(rules_list, "rules")
        elif isinstance(doc, list):
            kind = "pack"
            if not doc:
                errors.append("规则包为空")
            else:
                _check_pack(doc, "rules")
        elif isinstance(doc, dict):
            kind = "rule"
            count = 1
            errors.extend(_validate_one_rule(kb_schema, doc, ""))
        else:
            errors.append("规则文件必须是 JSON 对象（单条规则，或 {\"rules\": [...]} / 数组形式的规则包）")

    ok = not errors
    payload = {"ok": ok, "file": str(path), "kind": kind, "count": count, "errors": errors}
    if args.json:
        _emit_json(payload)
    elif ok:
        if kind == "pack":
            print(f"校验通过：规则包 {path} 共 {count} 条规则。")
        else:
            print(f"校验通过：{path}（规则 {doc.get('id', '?')} · {doc.get('title', '')}）")
    else:
        print(f"校验失败：{path}（{len(errors)} 项错误）", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
    return 0 if ok else 1


def _import_result_ok(res: Any) -> bool:
    if not isinstance(res, dict):
        return bool(res) if isinstance(res, bool) else True
    for key in ("ok", "success"):
        if key in res and res[key] is not None:
            return bool(res[key])
    errs = res.get("errors") or []
    if errs:
        return False
    for key in ("imported", "imported_count", "added", "count"):
        if key in res and isinstance(res[key], (int, float)) and not isinstance(res[key], bool):
            return res[key] > 0
    return True


def _print_errors_block(prefix: str, errors: Any) -> None:
    if not errors:
        return
    if isinstance(errors, str):
        errors = [errors]
    if isinstance(errors, dict):
        errors = [errors]
    if not isinstance(errors, (list, tuple)):
        errors = [errors]
    for e in errors:
        if isinstance(e, dict):
            e = json.dumps(e, ensure_ascii=False, default=str)
        print(f"  - {prefix}{e}", file=sys.stderr)


def _cmd_rules_import(args: argparse.Namespace) -> int:
    from .kb.store import RuleStore

    path = Path(args.file)
    if not path.is_file():
        raise CliError(f"规则文件不存在：{path}", 1)
    rs = RuleStore(paths.app_data_dir())
    try:
        res = rs.import_pack(path)
    except Exception as exc:
        errs = getattr(exc, "errors", None)
        if isinstance(errs, list) and errs:
            if args.json:
                _emit_json({"ok": False, "errors": [str(e) for e in errs]})
            else:
                print(f"导入失败：{exc}", file=sys.stderr)
            return 1
        raise CliError(f"导入失败：{exc}", 1) from exc
    ok = _import_result_ok(res)
    if args.json:
        _emit_json(res)
    elif ok:
        n = _first_present(res, ("imported", "imported_count", "added", "count")) if isinstance(res, dict) else None
        msg = "导入成功"
        if n is not None:
            msg += f"：{n} 条规则"
        if isinstance(res, dict) and res.get("ids"):
            msg += f"（{', '.join(str(i) for i in res['ids'])}）"
        backup = _first_present(res, ("version_id", "backup", "backup_path", "backup_file")) if isinstance(res, dict) else None
        if backup:
            msg += f" · 原状态已备份为版本 {backup}"
        print(msg + "。")
    else:
        print("导入失败：", file=sys.stderr)
        if isinstance(res, dict):
            _print_errors_block("", res.get("errors") or res.get("error") or res.get("detail") or res)
        else:
            _print_errors_block("", res)
    return 0 if ok else 1


def _cmd_rules_export(args: argparse.Namespace) -> int:
    from .kb.store import RuleStore

    rs = RuleStore(paths.app_data_dir())
    pack = rs.export_pack()
    if isinstance(pack, dict) and isinstance(pack.get("rules"), list):
        n = len(pack["rules"])
    elif isinstance(pack, list):
        n = len(pack)
    else:
        n = 0
    out = getattr(args, "out", None)
    if out:
        p = Path(out)
        if p.parent and not p.parent.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(pack, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
        if args.json:
            _emit_json({"out": str(p), "count": n})
        else:
            print(f"已导出 {n} 条规则到 {p}")
        return 0
    if args.json:
        _emit_json(pack)
    else:
        print(json.dumps(pack, ensure_ascii=False, indent=2, default=str))
    return 0


def _cmd_rules_versions(args: argparse.Namespace) -> int:
    from .kb.store import RuleStore

    rs = RuleStore(paths.app_data_dir())
    versions = rs.list_versions()
    if args.json:
        _emit_json(versions)
        return 0
    if not versions:
        print("暂无版本记录。")
        return 0
    headers = ["版本", "创建时间", "规则数"]
    rows = []
    for v in versions:
        if not isinstance(v, dict):
            rows.append([_cell(v), "", ""])
            continue
        rows.append([
            _first_present(v, ("version_id", "id", "version", "name")),
            _first_present(v, ("created_at", "time", "timestamp", "at")),
            _first_present(v, ("rule_count", "count", "rules")),
        ])
    print(_table(headers, rows, "lll"))
    print("回滚命令：disklens rules rollback <版本>")
    return 0


def _cmd_rules_rollback(args: argparse.Namespace) -> int:
    from .kb.store import RuleStore

    rs = RuleStore(paths.app_data_dir())
    try:
        res = rs.rollback(args.version_id)
    except Exception as exc:
        raise CliError(f"回滚失败：{exc}", 1) from exc
    if args.json:
        _emit_json(res)
    else:
        ok = _import_result_ok(res) if isinstance(res, dict) and any(k in res for k in ("ok", "success")) else True
        if isinstance(res, dict) and res.get("errors"):
            ok = False
        if ok:
            extra = ""
            if isinstance(res, dict):
                n = _first_present(res, ("restored", "count", "rules", "imported"))
                if isinstance(n, int):
                    extra = f"（{n} 条规则）"
            print(f"已回滚到版本 {args.version_id}{extra}。")
        else:
            print(f"回滚失败：版本 {args.version_id}", file=sys.stderr)
            if isinstance(res, dict):
                _print_errors_block("", res.get("errors") or res.get("error") or res)
            return 1
    if isinstance(res, dict) and res.get("ok") is False:
        return 1
    return 0


# --------------------------------------------------------------------------- software
def _cmd_software(args: argparse.Namespace) -> int:
    from .kb.loader import load_active_rules
    from .kb.matcher import match_rules, software_summary

    store = _open_store(args)
    try:
        sid = _require_snapshot(store, args.snapshot_id)
        rules = load_active_rules(paths.app_data_dir())
        claims = match_rules(store, sid, rules)
        rules_by_id = {r.id: r for r in rules}
        summary = software_summary(claims, rules_by_id)
    finally:
        store.close()
    if args.json:
        _emit_json(summary)
        return 0
    if not summary:
        print(f"快照 #{sid}：未匹配到任何软件资源。")
        return 0
    total = sum(int(s.get("total_bytes") or 0) for s in summary)
    nres = sum(len(s.get("resources") or []) for s in summary)
    print(f"软件资源（快照 #{sid}）：{len(summary)} 个软件 · {nres} 条资源 · 合计 {human_bytes(total)}")
    for s in summary:
        name = s.get("software_name") or s.get("software_id") or "?"
        print(f"  {name}  {human_bytes(s.get('total_bytes') or 0)}")
        for r in s.get("resources") or []:
            rtype = r.get("resource_type")
            rtype_txt = f"（{rtype}）" if rtype else ""
            rel = r.get("root_rel_path") or "."
            print(
                f"    [{r.get('risk', '?')}] {r.get('title', '')}{rtype_txt}  {human_bytes(r.get('bytes') or 0)} · "
                f"{r.get('file_count', 0)} 个文件 · {rel}"
            )
    return 0


# --------------------------------------------------------------------------- plan
def _plan_to_dict(p: Any) -> dict:
    if isinstance(p, dict):
        out = dict(p)
        items = out.get("items") or []
        out["items"] = [_to_plain(it) for it in items]
        return out
    return asdict(p)


def _cmd_plan(args: argparse.Namespace) -> int:
    from .decide.planner import make_plans

    if args.target_gb is None or args.target_gb < 0:
        raise CliError("--target-gb 必须是非负数", 2)
    target_bytes = int(args.target_gb * 1e9)
    if target_bytes <= 0:
        raise CliError("--target-gb 换算后必须至少 1 字节（例如 0.000001 约等于 1 KB）", 2)
    store = _open_store(args)
    try:
        sid = _require_snapshot(store, args.snapshot_id)
        cands, _rules, _dup_run = _build_candidates(store, sid, bool(args.include_stat))
        plans = make_plans(cands, target_bytes)
    finally:
        store.close()

    plan_dicts = [_plan_to_dict(p) for p in plans]
    if args.json:
        _emit_json(plan_dicts)
        return 0
    print(
        f"快照 #{sid} · 目标 {human_bytes(target_bytes)}（{args.target_gb:g} GB）· 候选 {len(cands)} 项"
        + ("（含超大文件）" if args.include_stat else "")
    )
    if not plan_dicts:
        print("未生成任何清理方案。")
        return 0
    for pd in plan_dicts:
        feasible = "可达成" if pd.get("feasible") else "不可达成（可清理合计不足目标）"
        print()
        print(
            f"【{pd.get('label')}】{pd.get('profile')} · ID {pd.get('id')} · 目标 {human_bytes(pd.get('target_bytes') or 0)} · "
            f"合计 {human_bytes(pd.get('total_bytes') or 0)} · {feasible}"
        )
        for note in pd.get("notes") or []:
            print(f"  说明：{note}")
        items = pd.get("items") or []
        if not items:
            print("  （无可选清理项）")
            continue
        rows = [
            [it.get("risk", ""), human_bytes(it.get("bytes") or 0), it.get("kind", ""), it.get("id", ""), it.get("title", "")]
            for it in items
            if isinstance(it, dict)
        ]
        if rows:
            for line in _table(["风险", "大小", "类型", "候选 ID", "标题"], rows, "lrlll").splitlines():
                print("  " + line)
    return 0


# --------------------------------------------------------------------------- apply
def _confirm_yes(args: argparse.Namespace, selected: list[Any]) -> bool:
    total = sum(int(_get(c, "bytes", 0) or 0) for c in selected)
    mode_txt = args.mode or "按各候选默认"
    question = f"将执行 {len(selected)} 项清理（约 {human_bytes(total)}，模式 {mode_txt}）。输入 yes 继续："
    if args.json:
        sys.stderr.write(question)
        sys.stderr.flush()
        ans = input()
    else:
        ans = input(question)
    return ans.strip().lower() == "yes"


def _cmd_apply(args: argparse.Namespace) -> int:
    from .execute.executor import execute

    store = _open_store(args)
    try:
        sid = _require_snapshot(store, args.snapshot_id)
        cands, _rules, _dup_run = _build_candidates(store, sid, True)
        by_id: dict[str, Any] = {}
        for c in cands:
            cid = _get(c, "id")
            if cid is not None:
                by_id[str(cid)] = c
        requested: list[str] = []
        for cid in args.candidates:
            if cid not in requested:
                requested.append(cid)
        unknown = [cid for cid in requested if cid not in by_id]
        if unknown:
            raise CliError(
                "未知候选 ID：" + ", ".join(unknown) + "（可用 `disklens plan <快照> --target-gb ... --include-stat` 或 `software` 查看可用候选）",
                2,
            )
        selected = [by_id[cid] for cid in requested]
        if not args.yes:
            if sys.stdin is None or not sys.stdin.isatty():
                raise CliError("未指定 --yes 且当前不是交互终端，已拒绝执行（确认无误请加 --yes）", 2)
            if not _confirm_yes(args, selected):
                print("已取消，未执行任何操作。", file=sys.stderr)
                return 2
        op_id = execute(store, selected, mode=args.mode)
        op = store.get_operation(op_id)
        items = store.list_operation_items(op_id)
    finally:
        store.close()

    if op is None:
        raise CliError(f"操作 #{op_id} 已创建但未找到记录", 1)
    if args.json:
        _emit_json({"op_id": op_id, "operation": op})
    else:
        status = op.get("status")
        print(
            f"操作 #{op_id} 已结束：状态 {status} · 模式 {op.get('mode')} · 计划 {human_bytes(op.get('planned_bytes') or 0)} · "
            f"已执行 {human_bytes(op.get('executed_bytes') or 0)} · 实测释放 {human_bytes(op.get('freed_measured'))}"
        )
        counts: dict[str, int] = {}
        for it in items:
            st = str(it.get("status") or "?")
            counts[st] = counts.get(st, 0) + 1
        if counts:
            summary = " · ".join(f"{k} {v}" for k, v in counts.items())
            print(f"  明细 {len(items)} 项：{summary}")
        for it in items:
            st = str(it.get("status") or "")
            if st not in ("done", "restored"):
                print(f"    {st}：{it.get('path')} — {it.get('error') or ''}")
        if op.get("manifest_path"):
            print(f"  隔离清单：{op.get('manifest_path')}")
    return 0 if op.get("status") == "done" else 1


# --------------------------------------------------------------------------- ops
def _print_operation(detail: dict) -> None:
    op = detail.get("operation") or {}
    items = detail.get("items") or []
    print(
        f"操作 #{op.get('id')} · 状态 {op.get('status')} · 模式 {op.get('mode')} · "
        f"开始 {op.get('started_at')} · 结束 {op.get('finished_at') or '-'}"
    )
    print(
        f"  计划 {human_bytes(op.get('planned_bytes') or 0)} · 已执行 {human_bytes(op.get('executed_bytes') or 0)} · "
        f"实测释放 {human_bytes(op.get('freed_measured'))} · 明细 {len(items)} 项"
    )
    if op.get("manifest_path"):
        print(f"  隔离清单：{op.get('manifest_path')}")
    if op.get("summary"):
        print(f"  摘要：{op.get('summary')}")
    if items:
        rows = [
            [
                it.get("status"), human_bytes(it.get("bytes") or 0), it.get("risk") or "-",
                it.get("path") or "", (it.get("error") or "").replace("\n", " "),
            ]
            for it in items
        ]
        print(_table(["状态", "大小", "风险", "路径", "错误"], rows, "lrlll"))


def _cmd_ops_list(args: argparse.Namespace) -> int:
    from .execute import ops as ops_mod

    store = _open_store(args)
    try:
        rows = ops_mod.list_operations(store)
    finally:
        store.close()
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        print("暂无操作记录。")
        return 0
    table_rows = [
        [
            r.get("id"), r.get("status"), r.get("mode"), r.get("started_at"),
            human_bytes(r.get("planned_bytes") or 0), human_bytes(r.get("executed_bytes") or 0),
            human_bytes(r.get("freed_measured")),
        ]
        for r in rows
    ]
    print(_table(["ID", "状态", "模式", "开始时间", "计划", "已执行", "实测释放"], table_rows, "rlllrrr"))
    return 0


def _cmd_ops_show(args: argparse.Namespace) -> int:
    from .execute import ops as ops_mod

    store = _open_store(args)
    try:
        if store.get_operation(args.op_id) is None:
            raise CliError(f"未找到操作 #{args.op_id}", 1)
        detail = ops_mod.operation_detail(store, args.op_id)
    finally:
        store.close()
    if args.json:
        _emit_json(detail)
        return 0
    if isinstance(detail, dict):
        _print_operation(detail)
    else:
        print(detail)
    return 0


_RESULT_LABELS = {
    "restored": "已恢复",
    "failed": "失败",
    "skipped": "跳过",
    "freed_bytes": "释放字节",
    "files": "文件数",
    "items": "明细",
    "error": "错误",
    "ok": "成功",
}


def _print_result(verb: str, op_id: int, res: Any) -> None:
    print(f"操作 #{op_id} {verb}结果：")
    if not isinstance(res, dict):
        print(f"  {res}")
        return
    for k, v in res.items():
        label = _RESULT_LABELS.get(k, k)
        if isinstance(v, list):
            if v and all(isinstance(x, dict) for x in v):
                print(f"  {label}：{len(v)} 项")
                for x in v[:20]:
                    brief = {kk: x.get(kk) for kk in ("path", "orig_path", "stored_rel", "status", "error") if x.get(kk) not in (None, "")}
                    print("    " + (json.dumps(brief, ensure_ascii=False, default=str) if brief else json.dumps(x, ensure_ascii=False, default=str)))
                if len(v) > 20:
                    print(f"    … 另有 {len(v) - 20} 项")
            else:
                print(f"  {label}：{json.dumps(v, ensure_ascii=False, default=str)}")
        elif isinstance(v, dict):
            print(f"  {label}：{json.dumps(v, ensure_ascii=False, default=str)}")
        elif isinstance(v, bool):
            print(f"  {label}：{'是' if v else '否'}")
        elif k in ("freed_bytes", "bytes", "size") and isinstance(v, int):
            print(f"  {label}：{human_bytes(v)}（{v} 字节）")
        elif v is None:
            print(f"  {label}：-")
        else:
            print(f"  {label}：{v}")


def _cmd_ops_restore(args: argparse.Namespace) -> int:
    from .execute import ops as ops_mod
    from .execute.quarantine import Quarantine

    store = _open_store(args)
    try:
        if store.get_operation(args.op_id) is None:
            raise CliError(f"未找到操作 #{args.op_id}", 1)
        res = ops_mod.restore_operation(store, args.op_id, Quarantine(paths.quarantine_dir()))
    finally:
        store.close()
    if args.json:
        _emit_json(res)
    else:
        _print_result("恢复", args.op_id, res)
    if isinstance(res, dict):
        if res.get("error"):
            print(f"错误：{res['error']}", file=sys.stderr)
            return 1
        if int(res.get("failed") or 0) > 0:
            return 1
    return 0


def _cmd_ops_purge(args: argparse.Namespace) -> int:
    from .execute import ops as ops_mod
    from .execute.quarantine import Quarantine

    store = _open_store(args)
    try:
        if store.get_operation(args.op_id) is None:
            raise CliError(f"未找到操作 #{args.op_id}", 1)
        res = ops_mod.purge_quarantine(store, args.op_id, Quarantine(paths.quarantine_dir()))
    finally:
        store.close()
    if args.json:
        _emit_json(res)
    else:
        _print_result("永久清除隔离区", args.op_id, res)
    if isinstance(res, dict) and res.get("error"):
        print(f"错误：{res['error']}", file=sys.stderr)
        return 1
    return 0


# --------------------------------------------------------------------------- engines / gui
def _cmd_engines(args: argparse.Namespace) -> int:
    from .engines.czkawka import CzkawkaEngine

    status = CzkawkaEngine().status()
    data = _to_plain(status)
    if args.json:
        _emit_json(data)
        return 0
    if not isinstance(data, dict):
        print(data)
        return 0
    print(f"引擎：{data.get('name') or 'czkawka'} · {'可用' if data.get('available') else '不可用'}")
    print(f"  路径：{data.get('path') or '（未找到）'}")
    print(f"  版本：{data.get('version') or '未知'}")
    if data.get("note"):
        print(f"  说明：{data.get('note')}")
    return 0


def _cmd_gui(args: argparse.Namespace) -> int:
    from .ui.app import main as gui_main

    rc = gui_main([])
    return int(rc) if isinstance(rc, int) else 0


# --------------------------------------------------------------------------- parser
def _add_common(p: argparse.ArgumentParser, *, json_default: Any = False) -> None:
    """Add ``--db`` / ``--json`` to a subparser without clobbering parent values."""
    p.add_argument("--db", metavar="PATH", default=argparse.SUPPRESS, help="覆盖数据库路径")
    if json_default is not False:
        p.add_argument("--json", action="store_true", default=json_default, help="输出 JSON 到标准输出")


def _add_json_flag(p: argparse.ArgumentParser, default: Any = False) -> None:
    p.add_argument("--json", action="store_true", default=default, help="输出 JSON 到标准输出")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="disklens",
        description="DiskLens — 离线、开源的 Windows 磁盘空间管理器（强引擎、薄管理层）",
    )
    parser.add_argument("--version", action="version", version=f"disklens {__version__}")
    parser.add_argument("--db", metavar="PATH", default=None, help="覆盖数据库路径（默认：应用数据目录/disklens.db）")
    sub = parser.add_subparsers(dest="command", metavar="<命令>")
    sub.required = True

    # scan
    p = sub.add_parser("scan", help="扫描目录/卷并保存快照")
    p.add_argument("root", help="要扫描的根路径（如 E:\\ 或某个目录）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_scan)

    # snapshots
    p = sub.add_parser("snapshots", help="列出快照")
    p.add_argument("--volume", metavar="K", default=None, help="只列某个卷（volume_key）的快照")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_snapshots)

    # top
    p = sub.add_parser("top", help="列出快照中最大的文件")
    p.add_argument("snapshot_id", type=int, metavar="SNAPSHOT_ID")
    p.add_argument("--limit", type=int, default=50, metavar="N", help="返回条数上限（默认 50）")
    p.add_argument("--min-bytes", type=int, default=0, metavar="B", help="最小字节数（默认 0）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_top)

    # tree
    p = sub.add_parser("tree", help="按目录层级展示空间占用（treemap 数据）")
    p.add_argument("snapshot_id", type=int, metavar="SNAPSHOT_ID")
    p.add_argument("--rel", metavar="PATH", default="", help="快照内相对路径（默认根）")
    p.add_argument("--depth", type=int, default=3, metavar="N", help="展开深度（默认 3）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_tree)

    # diff
    p = sub.add_parser("diff", help="对比两个快照")
    p.add_argument("a", type=int, metavar="A")
    p.add_argument("b", type=int, metavar="B")
    p.add_argument("--limit", type=int, default=50, metavar="N", help="各列表条数上限（默认 50）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_diff)

    # dupes
    p = sub.add_parser("dupes", help="用 Czkawka 查找重复文件并存库")
    p.add_argument("roots", nargs="+", metavar="ROOT", help="查找范围（一个或多个目录）")
    p.add_argument("--min-size", type=int, default=8192, metavar="B", help="最小文件字节数（默认 8192）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_dupes)

    # rules
    p_rules = sub.add_parser("rules", help="软件资源规则库（list/validate/import/export/versions/rollback）")
    _add_common(p_rules)
    _add_json_flag(p_rules, default=False)
    rules_sub = p_rules.add_subparsers(dest="rules_action", metavar="<操作>")
    rules_sub.required = True
    rp = rules_sub.add_parser("list", help="列出生效规则（内置 + 用户）")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_list)
    rp = rules_sub.add_parser("validate", help="校验规则文件或规则包（非法时退出码 1）")
    rp.add_argument("file", metavar="FILE")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_validate)
    rp = rules_sub.add_parser("import", help="导入规则文件/规则包")
    rp.add_argument("file", metavar="FILE")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_import)
    rp = rules_sub.add_parser("export", help="导出规则包（默认打印到 stdout）")
    rp.add_argument("--out", metavar="FILE", default=None, help="写入指定文件")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_export)
    rp = rules_sub.add_parser("versions", help="列出用户规则库版本")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_versions)
    rp = rules_sub.add_parser("rollback", help="回滚到指定版本")
    rp.add_argument("version_id", metavar="VERSION_ID")
    _add_common(rp)
    _add_json_flag(rp, default=argparse.SUPPRESS)
    rp.set_defaults(func=_cmd_rules_rollback)

    # software
    p = sub.add_parser("software", help="匹配规则并汇总快照中的软件资源占用")
    p.add_argument("snapshot_id", type=int, metavar="SNAPSHOT_ID")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_software)

    # plan
    p = sub.add_parser("plan", help="生成清理方案（保守/均衡/深度）")
    p.add_argument("snapshot_id", type=int, metavar="SNAPSHOT_ID")
    p.add_argument("--target-gb", type=float, required=True, metavar="FLOAT", help="目标释放量（GB，1 GB = 1e9 字节）")
    p.add_argument("--include-stat", action="store_true", help="并入超大文件候选（R3，需逐项审核）")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_plan)

    # apply
    p = sub.add_parser("apply", help="执行选中的清理候选")
    p.add_argument("snapshot_id", type=int, metavar="SNAPSHOT_ID")
    p.add_argument("--candidate", dest="candidates", action="append", required=True, metavar="ID", help="候选 ID（可重复指定）")
    p.add_argument("--mode", choices=["quarantine", "trash", "delete", "native_cli"], default=None, help="强制清理方式（默认按各候选自身方式）")
    p.add_argument("--yes", action="store_true", help="跳过交互确认")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_apply)

    # ops
    p_ops = sub.add_parser("ops", help="清理操作记录（list/show/restore/purge）")
    _add_common(p_ops)
    _add_json_flag(p_ops, default=False)
    ops_sub = p_ops.add_subparsers(dest="ops_action", metavar="<操作>")
    ops_sub.required = True
    op = ops_sub.add_parser("list", help="列出操作记录")
    _add_common(op)
    _add_json_flag(op, default=argparse.SUPPRESS)
    op.set_defaults(func=_cmd_ops_list)
    op = ops_sub.add_parser("show", help="查看操作明细")
    op.add_argument("op_id", type=int, metavar="OP_ID")
    _add_common(op)
    _add_json_flag(op, default=argparse.SUPPRESS)
    op.set_defaults(func=_cmd_ops_show)
    op = ops_sub.add_parser("restore", help="从隔离区恢复该操作的条目")
    op.add_argument("op_id", type=int, metavar="OP_ID")
    _add_common(op)
    _add_json_flag(op, default=argparse.SUPPRESS)
    op.set_defaults(func=_cmd_ops_restore)
    op = ops_sub.add_parser("purge", help="永久清除该操作在隔离区中的文件")
    op.add_argument("op_id", type=int, metavar="OP_ID")
    _add_common(op)
    _add_json_flag(op, default=argparse.SUPPRESS)
    op.set_defaults(func=_cmd_ops_purge)

    # engines
    p = sub.add_parser("engines", help="查看查重引擎（Czkawka）状态")
    _add_common(p)
    _add_json_flag(p)
    p.set_defaults(func=_cmd_engines)

    # gui
    p = sub.add_parser("gui", help="启动图形界面")
    _add_common(p)
    p.set_defaults(func=_cmd_gui)

    return parser


# --------------------------------------------------------------------------- entry
def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except SystemExit:
        raise
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0
    except CliError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return exc.code
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — CLI boundary: friendly error + non-zero exit
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        if os.environ.get("DISKLENS_DEBUG"):
            traceback.print_exc()
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
