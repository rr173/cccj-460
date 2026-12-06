# -*- coding: utf-8 -*-
"""可追溯展品交付：夹具使用期、接触入账、追溯通知、复检与交付判定。

本模块只操作后台台账状态字典（``backend.Backend.state``），不做 HTTP、不做
台端通信，便于在集成测试里直接对台账做顺序断言。所有写操作都在后台同一把
锁内被调用，因此“交付 / 通知 / 复检 / 接触入账”的并发到达总能解释为一个
一致的受理顺序；本模块保证：

1. 使用期（tenure）：每只夹具登记即有第 1 个使用期；后台核实某次维修合格
   （``settle_repair`` 的 success 一次性落账）时旧期封口、新期开启，二者在
   同一次状态变更里完成。旧期永久保留、可查询、可被通知引用。
2. 接触（contact）：
   - 取票成功的每只 take 编号、换夹成功的新夹具，各登记一次“装上展品”接触；
   - 工序确认成功时，按实际使用编号 use_fids 各登记一次工序接触；
   - 接触与票结清 / 工序确认在同一状态变更内生效，带 dedup 键，重送不重复；
   - 归还、换下、检修放行都不删除既有接触。
   每条接触记录其入账时夹具的当前使用期，以及对应的票（ticket）或工序
   （confirm）。
3. 通知（notice）针对一个使用期发布，是“持续覆盖”而非快照：展品行由当前
   接触（按 tenure_id 匹配）与可能在该期装上该夹具的未决取/换夹票实时算出。
   同一件展品在一张通知里只出现一行。
4. 复检（reinspection）按“通知 + 展品 + 本次覆盖的已证实接触集合”登记，
   只解除这些接触在该通知下的原因；未决票原因必须先结清；之后新增或补实的
   接触仍构成原因。
5. 交付（delivery）每件（每组 = 一件新受理展品）登记一次，记录接收方；
   交付门禁要求工序全完成、夹具实际退齐、组无未决票、且跨所有通知没有
   待核实 / 待复检的开放原因。交付之后才发布的通知命中时，交付与接收方
   原样可查。

升级前已受理的组带 ``traceable=False``：继续走原办理方式，不生成接触、
不进入追溯通知的展品行，查询时明确标注不在追溯范围。
"""
from __future__ import annotations

import time
from typing import Any

TRACE_SCHEMA = 2

# 通知下展品的处置分类（稳定码 + 中文说明）
DISPOSITION_WITHHELD = "withhold"          # 未交付且有开放原因：须扣留
DISPOSITION_RECALL = "recall"              # 已交付且有开放原因：须追回
DISPOSITION_AWAITING_TICKET = "awaiting_ticket"  # 只剩未决票原因：等票据结果
DISPOSITION_NO_ACTION = "no_action"       # 有接触记录但当前无开放原因：无需处置

DISPOSITION_LABELS = {
    DISPOSITION_WITHHELD: "尚未交付·须扣留",
    DISPOSITION_RECALL: "已交付·须追回",
    DISPOSITION_AWAITING_TICKET: "仅剩待核实原因·等待票据结果",
    DISPOSITION_NO_ACTION: "有接触记录·目前无需处置",
}


# ---------------------------------------------------------------- 状态迁移

def alloc(st: dict, prefix: str) -> str:
    """追溯记录自己的全局序号（TN/CT/OP/NT/RI/DL 共用），与既有 T/R 序号
    互不干扰：升级前后的票据号、维修单号保持原约定。同一把锁内按调用顺序
    递增，因此追溯记录号顺序同样反映受理顺序。"""
    st["trace_seq"] = int(st.get("trace_seq", 0)) + 1
    return "%s-%d" % (prefix, st["trace_seq"])


def id_num(rid: str) -> int:
    """记录号 ``PREFIX-<trace_seq>`` 的序号部分；按它排序即按受理顺序。"""
    try:
        return int(str(rid).rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return 0


def blank_trace_collections(st: dict) -> None:
    for key, default in (
            ("tenures", {}), ("tenure_current", {}), ("exhibits", {}),
            ("contacts", {}), ("confirms", {}), ("notices", {}),
            ("reinspections", {}), ("deliveries", {})):
        st.setdefault(key, default)
    st["trace_schema"] = TRACE_SCHEMA


def migrate_if_needed(st: dict) -> bool:
    """把升级前的旧台账迁移到追溯 schema。

    旧组一律标记 traceable=False（沿用原办理方式、不在追溯范围、不补造接触）；
    为每只既有夹具补一条基线使用期，使升级后的新交接有期可属。迁移只增结构、
    不造任何接触 / 工序 / 交付 / 通知。返回是否发生了迁移（调用方负责落盘）。
    """
    if st.get("trace_schema", 0) >= TRACE_SCHEMA and "tenures" in st:
        blank_trace_collections(st)
        return False
    changed = True
    blank_trace_collections(st)
    now = time.time()
    for gid, g in st.get("groups", {}).items():
        g.setdefault("traceable", False)
        g["traceable"] = False
        st["exhibits"].setdefault(gid, {
            "gid": gid, "exhibit_id": gid, "name": None,
            "traceable": False, "legacy": True, "created_at": None})
    for fid in sorted(st.get("fixtures", {})):
        if fid in st["tenure_current"]:
            continue
        tid = alloc(st, "TN")
        st["tenures"][tid] = {
            "id": tid, "fixture": fid, "ordinal": 1,
            "started_at": now, "started_by": "migration_baseline",
            "repair_id": None, "ended_at": None, "ended_by": None,
            "current": True, "legacy_baseline": True}
        st["tenure_current"][fid] = tid
    return changed


def init_registration_tenures(st: dict) -> None:
    """POST /setup 全新台账：每只夹具从登记起拥有第 1 个使用期。"""
    now = time.time()
    for fid in st["fixtures"]:  # 按 setup 清单顺序
        tid = alloc(st, "TN")
        st["tenures"][tid] = {
            "id": tid, "fixture": fid, "ordinal": 1,
            "started_at": now, "started_by": "registration",
            "repair_id": None, "ended_at": None, "ended_by": None,
            "current": True, "legacy_baseline": False}
        st["tenure_current"][fid] = tid


# ---------------------------------------------------------------- 接触入账

def _group_traceable(st: dict, gid: str) -> bool:
    g = st.get("groups", {}).get(gid)
    if g is None:
        return False
    return g.get("traceable", True) is not False


def current_tenure_id(st: dict, fid: str) -> str | None:
    return st.get("tenure_current", {}).get(fid)


def add_contact(st: dict, *, fid: str, gid: str, kind: str,
                ref_type: str, ref_id: str, dedup: str,
                step: int | None = None, method_index: int | None = None,
                at: float | None = None) -> dict | None:
    """登记一条接触；同一 dedup 键已存在时原样返回（重送只记一次）。

    升级前旧组不产生接触。夹具缺少当前使用期（理论上不会）时补一条基线期，
    保证接触永远可归属。
    """
    if not _group_traceable(st, gid):
        return None
    for c in st["contacts"].values():
        if c.get("dedup") == dedup:
            return c
    tid = current_tenure_id(st, fid)
    if tid is None or tid not in st["tenures"]:
        tid = alloc(st, "TN")
        st["tenures"][tid] = {
            "id": tid, "fixture": fid,
            "ordinal": len([t for t in st["tenures"].values()
                            if t["fixture"] == fid]) + 1,
            "started_at": at or time.time(),
            "started_by": "implicit_baseline", "repair_id": None,
            "ended_at": None, "ended_by": None, "current": True,
            "legacy_baseline": True}
        st["tenure_current"][fid] = tid
    cid = alloc(st, "CT")
    rec = {
        "id": cid,
        "fixture": fid,
        "category": st.get("fixtures", {}).get(fid, {}).get("category"),
        "tenure_id": tid,
        "gid": gid,
        "exhibit_id": st.get("exhibits", {}).get(gid, {}).get("exhibit_id", gid),
        "kind": kind,  # take | swap_install | process
        "ref_type": ref_type,  # ticket | confirm
        "ref_id": ref_id,
        "step": step,
        "method_index": method_index,
        "dedup": dedup,
        "at": at if at is not None else time.time(),
    }
    st["contacts"][cid] = rec
    return rec


def record_ticket_contacts(st: dict, t: dict) -> list[str]:
    """票整笔 success 落账后登记“新装到展品上”的接触。

    普通取还票：每个 take 编号一条 take 接触（return 是拆下/归还，不登记）；
    换夹票：仅新替换件一条 swap_install 接触（旧件是被换下，其历史接触保留）。
    """
    ids: list[str] = []
    gid = t["group"]
    tid = t["id"]
    if t.get("kind") == "swap":
        c = add_contact(
            st, fid=t["new_fixture"], gid=gid, kind="swap_install",
            ref_type="ticket", ref_id=tid,
            dedup="ticket:%s:swap:%s" % (tid, t["new_fixture"]))
        if c:
            ids.append(c["id"])
        return ids
    for fid in sorted(t.get("take_ids", [])):
        c = add_contact(
            st, fid=fid, gid=gid, kind="take", ref_type="ticket", ref_id=tid,
            dedup="ticket:%s:take:%s" % (tid, fid))
        if c:
            ids.append(c["id"])
    return ids


def record_confirm(st: dict, gid: str, method_index: int,
                   use_fids: list[str], step_no: int) -> dict | None:
    """工序确认成功：落一条工序记录，并按实际使用编号各登记一条接触。

    返回工序记录（含 ``contact_ids``）；旧组不在追溯范围时返回 None。
    """
    if not _group_traceable(st, gid):
        return None
    opid = alloc(st, "OP")
    op = {"id": opid, "gid": gid, "step": step_no,
          "method_index": method_index, "use_fids": list(use_fids),
          "at": time.time(), "contact_ids": []}
    st["confirms"][opid] = op
    for fid in use_fids:
        c = add_contact(
            st, fid=fid, gid=gid, kind="process", ref_type="confirm",
            ref_id=opid, step=step_no, method_index=method_index,
            dedup="confirm:%s:%s" % (opid, fid))
        if c is not None:
            op["contact_ids"].append(c["id"])
    return op


def rollover_tenure(st: dict, repair: dict) -> dict | None:
    """检修合格经后台核实后，旧使用期封口、开启新使用期（仅成功结清时调用）。"""
    fid = repair["fixture"]
    rid = repair["id"]
    now = time.time()
    cur_id = st.get("tenure_current", {}).get(fid)
    old = st["tenures"].get(cur_id) if cur_id else None
    if old is not None and not old.get("ended_at"):
        old["ended_at"] = now
        old["ended_by"] = "repair_verified:" + rid
        old["current"] = False
    ordinal = len([t for t in st["tenures"].values() if t["fixture"] == fid]) + 1
    tid = alloc(st, "TN")
    new = {
        "id": tid, "fixture": fid, "ordinal": ordinal,
        "started_at": now, "started_by": "repair_verified:" + rid,
        "repair_id": rid, "ended_at": None, "ended_by": None,
        "current": True, "legacy_baseline": False}
    st["tenures"][tid] = new
    st["tenure_current"][fid] = tid
    return new


# ---------------------------------------------------------------- 未决票原因

def pending_tickets(st: dict) -> list[dict]:
    return [t for t in st.get("tickets", {}).values()
            if t.get("status") == "pending"]


def pending_install_tickets(st: dict, fid: str, gid: str | None = None
                            ) -> list[dict]:
    """可能把 ``fid`` 新装到某展品上的未决取用 / 换夹票。

    - 普通票：fid 在 take_ids（取用安装）；fid 在 return_ids 是归还拆下，不算；
    - 换夹票：fid 是 new_fixture（换入安装）；fid 是 old_fixture 是被换下，不算。
    """
    out = []
    for t in pending_tickets(st):
        installs = False
        if fid in t.get("take_ids", []):
            installs = True
        if t.get("kind") == "swap" and t.get("new_fixture") == fid:
            installs = True
        if not installs:
            continue
        if gid is not None and t.get("group") != gid:
            continue
        out.append(t)
    return out


# ---------------------------------------------------------------- 通知 / 复检

def covered_contact_ids(st: dict, notice_id: str) -> set[str]:
    """该通知下已被某次复检覆盖的接触集合（覆盖按通知独立计算）。"""
    out: set[str] = set()
    for ri in st.get("reinspections", {}).values():
        if ri.get("notice_id") == notice_id:
            out.update(ri.get("contact_ids", []))
    return out


def delivery_for_gid(st: dict, gid: str) -> dict | None:
    for d in st.get("deliveries", {}).values():
        if d.get("gid") == gid:
            return d
    return None


def contact_view(c: dict, covered: bool = False,
                 clearance_ri: str | None = None) -> dict:
    return {
        "id": c["id"], "fixture": c["fixture"], "category": c.get("category"),
        "tenure_id": c["tenure_id"], "gid": c["gid"],
        "exhibit_id": c.get("exhibit_id"), "kind": c["kind"],
        "ref_type": c["ref_type"], "ref_id": c["ref_id"],
        "step": c.get("step"), "method_index": c.get("method_index"),
        "at": c.get("at"), "cleared_under_notice": covered,
        "reinspection_id": clearance_ri,
    }


def tenure_view(st: dict, t: dict, with_contacts: bool = False) -> dict:
    contacts = [c for c in st["contacts"].values() if c["tenure_id"] == t["id"]]
    view = {
        "id": t["id"], "fixture": t["fixture"], "ordinal": t["ordinal"],
        "category": st.get("fixtures", {}).get(t["fixture"], {}).get("category"),
        "started_at": t["started_at"], "started_by": t["started_by"],
        "repair_id": t.get("repair_id"),
        "ended_at": t.get("ended_at"), "ended_by": t.get("ended_by"),
        "current": bool(t.get("current")),
        "legacy_baseline": bool(t.get("legacy_baseline")),
        "contact_count": len(contacts),
        "exhibit_gids": sorted({c["gid"] for c in contacts}),
    }
    if with_contacts:
        view["contacts"] = [contact_view(c) for c in sorted(
            contacts, key=lambda c: (c.get("at", 0), c["id"]))]
    return view


def notice_public(n: dict) -> dict:
    return {k: n.get(k) for k in (
        "id", "tenure_id", "fixture", "title", "inspector", "note",
        "created_at")}


def delivery_view(d: dict) -> dict:
    return {k: d.get(k) for k in (
        "id", "gid", "exhibit_id", "exhibit_name", "receiver",
        "receiver_org", "note", "delivered_at")}


def exhibit_record_view(st: dict, gid: str) -> dict:
    ex = st.get("exhibits", {}).get(gid, {})
    g = st.get("groups", {}).get(gid, {})
    return {
        "gid": gid,
        "exhibit_id": ex.get("exhibit_id", gid),
        "name": ex.get("name"),
        "traceable": g.get("traceable", ex.get("traceable", True)),
        "legacy": bool(ex.get("legacy")),
        "created_at": ex.get("created_at"),
        "group_progress": g.get("progress"),
        "total_steps": len(g.get("steps", [])),
        "group_status": g.get("status"),
    }


def _ticket_reason_view(t: dict) -> dict:
    if t.get("kind") == "swap":
        basis = {"kind": "swap_install", "ticket": t["id"],
                 "old_fixture": t.get("old_fixture"),
                 "install_fixture": t.get("new_fixture"),
                 "station": t.get("station"), "group": t["group"],
                 "status": t["status"]}
    else:
        basis = {"kind": "take_install", "ticket": t["id"],
                 "install_fixtures": t.get("take_ids", []),
                 "station": t.get("station"), "group": t["group"],
                 "status": t["status"]}
    return basis


def build_notice_view(st: dict, notice_id: str) -> dict:
    """实时计算一张通知下的全部展品行（同展品一行，依据齐全）。"""
    n = st["notices"][notice_id]
    tenure = st["tenures"][n["tenure_id"]]
    fid = n["fixture"]
    covered = covered_contact_ids(st, notice_id)
    # 每个复检覆盖的接触 -> 复检号（用于展示清除依据）
    clearance_ri: dict[str, str] = {}
    for ri in st.get("reinspections", {}).values():
        if ri.get("notice_id") == notice_id:
            for cid in ri.get("contact_ids", []):
                clearance_ri.setdefault(cid, ri["id"])

    buckets: dict[str, dict[str, Any]] = {}

    def bucket(gid: str) -> dict:
        if gid not in buckets:
            buckets[gid] = {"contacts": [], "pending": []}
        return buckets[gid]

    for c in st["contacts"].values():
        if c["tenure_id"] == n["tenure_id"]:
            bucket(c["gid"])["contacts"].append(c)
    for t in pending_install_tickets(st, fid):
        bucket(t["group"])["pending"].append(t)

    rows = []
    for gid in sorted(buckets):
        b = buckets[gid]
        cs = sorted(b["contacts"], key=lambda c: (c.get("at", 0), c["id"]))
        active = [c for c in cs if c["id"] not in covered]
        pend = sorted(b["pending"], key=lambda t: t["id"])
        delivery = delivery_for_gid(st, gid)
        if active:
            disp = DISPOSITION_RECALL if delivery else DISPOSITION_WITHHELD
        elif pend:
            disp = DISPOSITION_AWAITING_TICKET
        else:
            disp = DISPOSITION_NO_ACTION
        ex = exhibit_record_view(st, gid)
        rows.append({
            "gid": gid,
            "exhibit_id": ex["exhibit_id"],
            "exhibit_name": ex["name"],
            "traceable": ex["traceable"],
            "classification": disp,
            "classification_label": DISPOSITION_LABELS[disp],
            "delivered": delivery is not None,
            "delivery": delivery_view(delivery) if delivery else None,
            "contacts": [
                contact_view(c, covered=c["id"] in covered,
                             clearance_ri=clearance_ri.get(c["id"]))
                for c in cs],
            "contact_basis_count": len(cs),
            "open_contact_ids": [c["id"] for c in active],
            "pending_reasons": [_ticket_reason_view(t) for t in pend],
            "pending_ticket_ids": [t["id"] for t in pend],
            "open_reason_count": len(active) + len(pend),
        })
    counts = {"exhibits": len(rows),
              "withhold": sum(1 for r in rows
                              if r["classification"] == DISPOSITION_WITHHELD),
              "recall": sum(1 for r in rows
                            if r["classification"] == DISPOSITION_RECALL),
              "awaiting_ticket": sum(
                  1 for r in rows
                  if r["classification"] == DISPOSITION_AWAITING_TICKET),
              "no_action": sum(1 for r in rows
                               if r["classification"] == DISPOSITION_NO_ACTION),
              "open_reasons": sum(r["open_reason_count"] for r in rows)}
    return {"notice": notice_public(n),
            "tenure": tenure_view(st, tenure),
            "fixture": {"id": fid,
                        "category": st.get("fixtures", {}).get(fid, {}).get(
                            "category"),
                        "home": st.get("fixtures", {}).get(fid, {}).get("home")},
            "exhibits": rows, "counts": counts}


def open_trace_reasons(st: dict, gid: str) -> list[dict]:
    """某展品跨所有通知的开放原因（交付门禁用）。"""
    reasons: list[dict] = []
    for nid in sorted(st.get("notices", {}), key=id_num):
        view = build_notice_view(st, nid)
        row = next((r for r in view["exhibits"] if r["gid"] == gid), None)
        if row is None:
            continue
        for cid in row["open_contact_ids"]:
            c = st["contacts"][cid]
            reasons.append({"type": "contact", "notice_id": nid,
                            "tenure_id": c["tenure_id"], "contact_id": cid,
                            "fixture": c["fixture"], "ref_type": c["ref_type"],
                            "ref_id": c["ref_id"]})
        for tid in row["pending_ticket_ids"]:
            reasons.append({"type": "pending_ticket", "notice_id": nid,
                            "ticket_id": tid})
    return reasons


def build_exhibit_view(st: dict, gid: str) -> dict:
    """单件展品（一组）的完整追溯档案。"""
    if gid not in st.get("groups", {}):
        raise KeyError(gid)
    ex = exhibit_record_view(st, gid)
    delivery = delivery_for_gid(st, gid)
    contacts = sorted(
        [c for c in st["contacts"].values() if c["gid"] == gid],
        key=lambda c: (c.get("at", 0), c["id"]))
    notice_states = []
    for nid in sorted(st.get("notices", {}), key=id_num):
        view = build_notice_view(st, nid)
        row = next((r for r in view["exhibits"] if r["gid"] == gid), None)
        notice_states.append({
            "notice_id": nid, "tenure_id": st["notices"][nid]["tenure_id"],
            "listed": row is not None,
            "classification": row["classification"] if row else None,
            "classification_label":
                row["classification_label"] if row else None,
            "open_contact_ids": row["open_contact_ids"] if row else [],
            "pending_ticket_ids": row["pending_ticket_ids"] if row else [],
        })
    reinspections = [ri for ri in st.get("reinspections", {}).values()
                     if ri.get("gid") == gid]
    return {
        "exhibit": ex,
        "delivery": delivery_view(delivery) if delivery else None,
        "traceable": ex["traceable"],
        "contacts": [contact_view(c) for c in contacts],
        "contact_count": len(contacts),
        "notice_states": notice_states,
        "reinspections": [dict(ri) for ri in sorted(
            reinspections, key=lambda r: id_num(r["id"]))],
        "open_reasons": open_trace_reasons(st, gid)
        if ex["traceable"] else [],
    }


def list_exhibits(st: dict) -> list[dict]:
    out = []
    for gid in sorted(st.get("groups", {})):
        ex = exhibit_record_view(st, gid)
        d = delivery_for_gid(st, gid)
        reasons = open_trace_reasons(st, gid) if ex["traceable"] else []
        out.append({
            **ex,
            "delivered": d is not None,
            "delivery": delivery_view(d) if d else None,
            "contact_count": len([c for c in st["contacts"].values()
                                  if c["gid"] == gid]),
            "open_reason_count": len(reasons),
            "open_reasons": reasons,
        })
    return out
