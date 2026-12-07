# -*- coding: utf-8 -*-
"""赞助方夹具押金担保与结算（只在本地台账登记，不发生真实资金划转）。

领域规则（与题面一一对应）
=========================
1. 担保账户 ``DA-n``：财务可多次入款（``FD-n``）、退还可退余额（``RF-n``）；
   多个组可共用同一账户。款项只登记在本地 JSON 台账。
2. 夹具面额 ``fixtures[fid].deposit_cents``：财务对**已登记**夹具设置的押金
   面额，单位整数分，必须大于零；每次改额只影响之后出票的快照。
3. 新受理组可在 ``POST /groups`` 带 ``guarantee_account`` 选用一个担保账户；
   未选（含升级前旧组）仍按原方式办理，本模块对其票/组完全不生效。
   选用担保的组只能取用 / 换入**有正面额**的夹具；出票时把该件面额快照进
   票据（``ticket.deposit_faces`` / ``deposit_face_new``），担保金额一律按
   出票时面额计，之后改面额不影响已出票、已成立的担保。
4. 每次取还票 success 结清时，为每个 ``take_ids`` 编号成立一笔担保 ``BG-n``；
   每次换夹票 success 结清时，为换入件成立一笔担保。担保在票 success 的同一
   变更内落账（与夹具去向、接触入账一致），重送/重复回执只结算一次。
5. 财务可对一笔**已成立**担保登记**一次**最终赔款 ``CL-n``，金额为整数分、
   可为零、最高为该笔出票面额；重复登记 409。
6. 一笔担保只有在两个条件**都**满足时才结算（扣除赔款、解除该笔留款）：
   (a) 后台已核实原件归还（取还票 return_ids success）或换下（换夹票
       old_fixture success）；(b) 已有赔款结论（含零赔款）。先定损可等归还，
       先归还可等定损，顺序无关。检修合格放行**不是**定损结论，不触发结算。
7. 同一夹具再次借出产生**新**担保；旧待结担保仍挂在原 ``BG-n`` 上，补录旧
   赔款只作用于旧笔，绝不占用新一笔的钱。
8. 资金准入采用与夹具可行性相同的“全组合”思想：发新票（含拟出票本身）与
   退余额前，把该账户相关的全部未决票按整笔 success/void 展开成 2^N 组合；
   每个组合下把“应扣赔款”（两条件齐备、本组合将扣除的赔款）与“仍需留住的
   担保”（未结算担保面额 + 本组合成功票将新成立的担保）相加，账户登记资金
   （入款−已退款）必须在**每个**组合都足够。于是同一张混合取还/换夹票里
   “旧件收回 + 新件交出”是同一结果：已定损旧件的赔款与释放在 success 组合
   内与新担保一并净额计算；票 void 时旧担保照旧全额留住。不把未核实的归还
   提前当余额，也不对每张未决票按满额冻结而拒绝本可足额办理的请求。

恒等式（按台账事实派生，不存储冗余余额）::

    入款 funded = 已退款 refunded + 已扣赔款 claimed
                + 当前留款 retained + 当前可退款 refundable

其中 claimed 只统计已结算担保的赔款；retained 统计所有 open 担保的出票面额。
情景安全可退额 ``safe_refundable = funded - refunded - max_σ(obligation_σ)``，
``obligation_σ = claims_due_σ + retained_σ``。
"""
from __future__ import annotations

import time
from itertools import product
from typing import Any

DEPOSIT_SCHEMA = 1


class DepositRuleError(Exception):
    """押金规则拒绝；HTTP 层按 ``code/payload`` 回 4xx 并整份回滚。"""

    def __init__(self, code: int, error: str, **extra):
        self.code = code
        self.error = error
        self.payload = {"error": error}
        self.payload.update(extra)
        super().__init__(error)


# ---------------------------------------------------------------- 序号/迁移

def alloc(st: dict, prefix: str) -> str:
    """押金台账自己的序号（DA/FD/RF/BG/CL/DF 共用 deposit_seq）。"""
    st["deposit_seq"] = int(st.get("deposit_seq", 0)) + 1
    return "%s-%d" % (prefix, st["deposit_seq"])


def id_num(rid: str) -> int:
    try:
        return int(str(rid).rsplit("-", 1)[1])
    except (IndexError, ValueError):
        return 0


def blank_deposit_collections(st: dict) -> None:
    for key, default in (
            ("deposit_accounts", {}), ("deposit_bonds", {}),
            ("deposit_claims", {}), ("deposit_face_log", [])):
        st.setdefault(key, default)
    st["deposit_schema"] = DEPOSIT_SCHEMA
    st.setdefault("deposit_seq", 0)


def migrate_if_needed(st: dict) -> bool:
    """旧台账（无押金结构）只增结构；旧组没有 guarantee_account，天然按原方式
    办理，不替任何历史票补造担保。返回是否发生迁移（调用方负责落盘）。"""
    if st.get("deposit_schema", 0) >= DEPOSIT_SCHEMA and "deposit_accounts" in st:
        blank_deposit_collections(st)
        return False
    blank_deposit_collections(st)
    return True


# ---------------------------------------------------------------- 金额校验

def parse_cents(value: Any, *, allow_zero: bool = False,
                field: str = "amount_cents") -> int:
    """金额一律整数分；拒绝布尔、浮点、字符串与负数。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise DepositRuleError(400, "bad_deposit_amount", field=field,
                               detail="金额必须是以分为单位的整数")
    if value < 0 or (value == 0 and not allow_zero):
        raise DepositRuleError(400, "bad_deposit_amount", field=field,
                               detail=("赔款金额可为零" if allow_zero
                                       else "押金/入款/退款金额必须大于零"))
    return value


def valid_face(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# ---------------------------------------------------------------- 派生余额

def account_totals(st: dict, aid: str) -> dict:
    acct = st["deposit_accounts"].get(aid)
    if acct is None:
        raise DepositRuleError(404, "unknown_deposit_account", account_id=aid)
    funded = sum(int(e["amount_cents"]) for e in acct.get("fundings", []))
    refunded = sum(int(e["amount_cents"]) for e in acct.get("refunds", []))
    claimed = 0
    retained = 0
    open_count = 0
    settled_count = 0
    for b in st.get("deposit_bonds", {}).values():
        if b.get("account_id") != aid:
            continue
        if b.get("status") == "settled":
            claimed += int(b.get("deducted_cents")
                           if b.get("deducted_cents") is not None
                           else b["claim"]["amount_cents"])
            settled_count += 1
        else:
            retained += int(b["face_cents"])
            open_count += 1
    return {
        "account_id": aid,
        "funded_cents": funded,
        "refunded_cents": refunded,
        "claimed_cents": claimed,
        "retained_cents": retained,
        "refundable_cents": funded - refunded - claimed - retained,
        "open_bond_count": open_count,
        "settled_bond_count": settled_count,
    }


def _pending_tickets(st: dict) -> list[dict]:
    return [t for tid, t in sorted(st.get("tickets", {}).items())
            if t.get("status") == "pending"]


def find_open_bond(st: dict, fixture: str, *, gid: str | None = None,
                   account_id: str | None = None) -> dict | None:
    """找某只夹具当前保管周期对应的、尚未核实归还的未结担保。

    系统不变量保证同一夹具至多一张未决票涉及它、且取出前旧归还必已结清，
    因此同一时刻至多一笔 ``open 且 return_verified=False`` 的担保；这里仍按
    组/账户与最新序号做优先匹配，避免任何歧义。
    """
    candidates = [b for b in st.get("deposit_bonds", {}).values()
                  if b.get("fixture") == fixture
                  and b.get("status") == "open"
                  and not b.get("return_verified")]
    if gid is not None:
        same_g = [b for b in candidates if b.get("gid") == gid]
        if same_g:
            candidates = same_g
    if account_id is not None:
        same_a = [b for b in candidates if b.get("account_id") == account_id]
        if same_a:
            candidates = same_a
    if not candidates:
        return None
    return sorted(candidates, key=lambda b: id_num(b["id"]))[-1]


def settle_if_ready(st: dict, b: dict) -> bool:
    """两条件齐备则一次性结算：赔款入账为已扣、整笔留款解除。

    结算后该担保不再计入 retained，其赔款计入 claimed；面额与赔款之差自动
    回到可退款池（由 account_totals 派生）。返回是否本次完成结算。
    """
    if b.get("status") != "open":
        return False
    claim = b.get("claim")
    if claim is not None and b.get("return_verified"):
        b["status"] = "settled"
        b["settled_at"] = time.time()
        b["deducted_cents"] = int(claim["amount_cents"])
        return True
    return False


def _mark_returned(st: dict, b: dict, t: dict, kind: str) -> None:
    b["return_verified"] = True
    b["return_ticket_id"] = t["id"]
    b["return_kind"] = kind  # "returned"（取还票归还）| "swapped_out"（换夹换下）
    b["return_verified_at"] = time.time()
    settle_if_ready(st, b)


def _create_bond(st: dict, *, account_id: str, gid: str, fixture: str,
                 face: Any, ticket: dict, issue_kind: str) -> dict:
    if not valid_face(face):
        # 准入时已校验并快照；走到这里说明票据缺少快照（不应发生）。
        raise DepositRuleError(500, "deposit_face_snapshot_missing",
                               ticket_id=t["id"], fixture=fixture)
    bid = alloc(st, "BG")
    bond = {
        "id": bid,
        "account_id": account_id,
        "gid": gid,
        "fixture": fixture,
        "face_cents": int(face),
        "created_at": time.time(),
        "issue_ticket_id": ticket["id"],
        "issue_kind": issue_kind,  # take | swap_install
        "return_verified": False,
        "return_ticket_id": None,
        "return_kind": None,
        "return_verified_at": None,
        "claim": None,
        "status": "open",
        "settled_at": None,
        "deducted_cents": None,
    }
    st["deposit_bonds"][bid] = bond
    return bond


def on_ticket_success(st: dict, t: dict) -> None:
    """票 success 结清的同一变更内挂接押金台账（settle_ticket 的唯一入口）。

    顺序：先按本票的归还/换下核实旧担保并尝试结算（混合票里旧件收回与新件
    交出是同一结果），再为本次取用/换入的夹具按出票快照成立新担保。
    """
    if t.get("kind") == "swap":
        old = t.get("old_fixture")
        if old:
            b = find_open_bond(st, old, gid=t.get("group"))
            if b is not None:
                _mark_returned(st, b, t, "swapped_out")
        aid = t.get("guarantee_account")
        if aid:
            face = t.get("deposit_face_new")
            if not valid_face(face):
                face = t.get("deposit_faces", {}).get(t.get("new_fixture"))
            _create_bond(st, account_id=aid, gid=t["group"],
                         fixture=t.get("new_fixture"), face=face,
                         ticket=t, issue_kind="swap_install")
        return
    for f in t.get("return_ids", []):
        b = find_open_bond(st, f, gid=t.get("group"))
        if b is not None:
            _mark_returned(st, b, t, "returned")
    aid = t.get("guarantee_account")
    if aid:
        faces = t.get("deposit_faces", {})
        for f in t.get("take_ids", []):
            _create_bond(st, account_id=aid, gid=t["group"], fixture=f,
                         face=faces.get(f), ticket=t, issue_kind="take")


# ---------------------------------------------------------------- 全组合资金情景

def project_scenario(st: dict, aid: str, tickets: list[dict],
                     outcomes: dict[str, str]) -> dict:
    """把一组未决票（可含拟出的 extra 票）按给定结果落到押金义务上。

    返回该组合下账户 aid 的应扣赔款 / 仍留担保 / 义务合计与逐笔明细。
    纯函数：不修改 st。
    """
    claims_due = 0
    retained = 0

    # 既成事实：已结算担保的赔款
    for b in st.get("deposit_bonds", {}).values():
        if b.get("account_id") == aid and b.get("status") == "settled":
            claims_due += int(b.get("deducted_cents")
                              if b.get("deducted_cents") is not None
                              else b["claim"]["amount_cents"])

    # 本组合中 success 票对夹具的归还/换下核实映射（夹具在未决票中至多出现
    # 一次，且角色唯一，见 backend._fixture_busy_in_pending）
    verify: dict[str, dict] = {}
    new_locks: list[tuple[str, int, str, str]] = []
    for t in tickets:
        tid = t["id"]
        if outcomes.get(tid, "void") != "success":
            continue  # 整笔未办：押金侧一切不动
        if t.get("kind") == "swap":
            old, new = t.get("old_fixture"), t.get("new_fixture")
            if old:
                verify.setdefault(old, {"ticket_id": tid,
                                        "kind": "swapped_out"})
            tacct = t.get("guarantee_account")
            face = t.get("deposit_face_new")
            if not valid_face(face):
                face = t.get("deposit_faces", {}).get(new)
            if tacct and valid_face(face):
                new_locks.append((tacct, int(face), new, tid))
        else:
            for f in t.get("return_ids", []):
                verify.setdefault(f, {"ticket_id": tid, "kind": "returned"})
            tacct = t.get("guarantee_account")
            if tacct:
                for f in t.get("take_ids", []):
                    face = t.get("deposit_faces", {}).get(f)
                    if valid_face(face):
                        new_locks.append((tacct, int(face), f, tid))

    lines: list[dict] = []
    # 既有未结担保在本组合下的处置
    for b in st.get("deposit_bonds", {}).values():
        if b.get("account_id") != aid or b.get("status") != "open":
            continue
        verified = bool(b.get("return_verified"))
        ev = verify.get(b["fixture"])
        verify_ticket = b.get("return_ticket_id")
        if not verified and ev is not None:
            verified = True
            verify_ticket = ev["ticket_id"]
        claim = b.get("claim")
        if claim is not None and verified:
            amount = int(claim["amount_cents"])
            claims_due += amount
            lines.append({"bond_id": b["id"], "fixture": b["fixture"],
                         "face_cents": b["face_cents"],
                         "claim_cents": amount,
                         "disposition": "claim_deducted_and_released",
                         "verify_ticket_id": verify_ticket})
        else:
            retained += int(b["face_cents"])
            if claim is not None:
                reason = "claim_registered_waiting_return"
            elif verified:
                reason = "return_verified_waiting_claim_conclusion"
            else:
                reason = "fixture_out_no_return_in_scenario"
            lines.append({"bond_id": b["id"], "fixture": b["fixture"],
                         "face_cents": b["face_cents"],
                         "claim_cents": int(claim["amount_cents"]) if claim else 0,
                         "disposition": "retained_full_face", "reason": reason,
                         "verify_ticket_id": verify_ticket})

    # 本组合 success 票将新成立的担保
    for tacct, face, f, tid in new_locks:
        if tacct != aid:
            continue
        retained += face
        lines.append({"bond_id": None, "fixture": f, "face_cents": face,
                      "claim_cents": 0,
                      "disposition": "new_guarantee_from_pending_ticket",
                      "ticket_id": tid})

    return {"claims_due_cents": claims_due, "retained_cents": retained,
            "obligation_cents": claims_due + retained, "lines": lines}


def scenario_analysis(st: dict, aid: str, *, extra_ticket: dict | None = None,
                      extra_refund: int = 0) -> dict:
    """枚举账户相关未决票（+拟出票）的全部 success/void 组合并给出资金结论。

    extra_refund 为拟登记退款额（尚未入账），用于退款准入；出票准入传 0。
    """
    totals = account_totals(st, aid)
    tickets = [t for t in _pending_tickets(st)
               if t.get("guarantee_account") == aid]
    if extra_ticket is not None:
        tickets = tickets + [extra_ticket]

    cash = totals["funded_cents"] - totals["refunded_cents"] - extra_refund
    combos: list[dict] = []
    worst = None
    for bits in product(("success", "void"), repeat=len(tickets)):
        outcomes = {t["id"]: bits[i] for i, t in enumerate(tickets)}
        proj = project_scenario(st, aid, tickets, outcomes)
        projected_refundable = cash - proj["obligation_cents"]
        combo = {
            "outcomes": outcomes,
            "claims_due_cents": proj["claims_due_cents"],
            "retained_cents": proj["retained_cents"],
            "obligation_cents": proj["obligation_cents"],
            "available_cash_cents": cash,
            "projected_refundable_cents": projected_refundable,
            "ok": projected_refundable >= 0,
            "lines": proj["lines"],
        }
        combos.append(combo)
        if worst is None or combo["obligation_cents"] > worst["obligation_cents"]:
            worst = combo

    safe_refundable = (totals["funded_cents"] - totals["refunded_cents"]
                       - worst["obligation_cents"])
    return {
        "account_id": aid,
        "ticket_ids": [t["id"] for t in tickets],
        "funded_cents": totals["funded_cents"],
        "refunded_cents": totals["refunded_cents"],
        "refundable_now_cents": totals["refundable_cents"],
        "available_cash_cents": cash,
        "worst_obligation_cents": worst["obligation_cents"],
        "worst_outcomes": worst["outcomes"],
        "safe_refundable_cents": safe_refundable,
        "combos": combos,
    }


def check_ticket_funds(st: dict, ticket: dict) -> dict | None:
    """出票资金准入：担保账户票在任一结果组合下都须覆盖应扣赔款+留款。

    非担保票直接放行（返回 None）。拒绝时抛 DepositRuleError(409)，携带首个
    失败组合、最坏组合与逐组合摘要，便于台端/财务核对。
    """
    aid = ticket.get("guarantee_account")
    if not aid:
        return None
    ana = scenario_analysis(st, aid, extra_ticket=ticket)
    bad = [c for c in ana["combos"] if not c["ok"]]
    if bad:
        first = bad[0]
        raise DepositRuleError(
            409, "deposit_funds_insufficient",
            account_id=aid,
            available_cents=ana["available_cash_cents"],
            required_cents=first["obligation_cents"],
            worst_obligation_cents=ana["worst_obligation_cents"],
            failing_outcomes=first["outcomes"],
            worst_outcomes=ana["worst_outcomes"],
            refundable_now_cents=ana["refundable_now_cents"],
            safe_refundable_cents=ana["safe_refundable_cents"],
            scenarios=_combo_summary(ana["combos"]))
    return ana


def check_refund(st: dict, aid: str, amount: int) -> dict:
    """退款资金准入：退款后在所有未决票结果组合下仍须足额覆盖义务。"""
    ana = scenario_analysis(st, aid, extra_refund=amount)
    if amount > ana["safe_refundable_cents"]:
        bad = [c for c in ana["combos"] if not c["ok"]]
        first = bad[0] if bad else ana["combos"][0]
        raise DepositRuleError(
            409, "deposit_refund_exceeds_safe_balance",
            account_id=aid,
            refund_requested_cents=amount,
            refundable_now_cents=ana["refundable_now_cents"],
            safe_refundable_cents=ana["safe_refundable_cents"],
            worst_obligation_cents=ana["worst_obligation_cents"],
            failing_outcomes=first["outcomes"],
            worst_outcomes=ana["worst_outcomes"],
            scenarios=_combo_summary(ana["combos"]))
    return ana


def _combo_summary(combos: list[dict]) -> list[dict]:
    return [{"outcomes": c["outcomes"],
             "claims_due_cents": c["claims_due_cents"],
             "retained_cents": c["retained_cents"],
             "obligation_cents": c["obligation_cents"],
             "projected_refundable_cents": c["projected_refundable_cents"],
             "ok": c["ok"]} for c in combos]


# ---------------------------------------------------------------- 视图

def _ticket_brief(t: dict | None) -> dict | None:
    if not t:
        return None
    receipt = t.get("receipt") or {}
    return {"id": t["id"], "kind": t.get("kind", "transfer"),
            "status": t["status"], "station": t.get("station"),
            "group": t.get("group"), "created_at": t.get("created_at"),
            "receipt_decision": receipt.get("decision")}


def bond_view(st: dict, b: dict, *, with_trace: bool = True) -> dict:
    out = {k: b.get(k) for k in (
        "id", "account_id", "gid", "fixture", "face_cents", "created_at",
        "issue_ticket_id", "issue_kind", "return_verified",
        "return_ticket_id", "return_kind", "return_verified_at",
        "claim", "status", "settled_at", "deducted_cents")}
    if with_trace:
        out["issue_ticket"] = _ticket_brief(
            st.get("tickets", {}).get(b.get("issue_ticket_id")))
        out["return_ticket"] = _ticket_brief(
            st.get("tickets", {}).get(b.get("return_ticket_id"))
            if b.get("return_ticket_id") else None)
        f = st.get("fixtures", {}).get(b["fixture"], {})
        out["fixture_deposit_cents_now"] = f.get("deposit_cents")
    return out


def account_view(st: dict, aid: str, *, with_scenarios: bool = True) -> dict:
    acct = st["deposit_accounts"][aid]
    totals = account_totals(st, aid)
    bonds = [bond_view(st, b)
             for b in sorted(st.get("deposit_bonds", {}).values(),
                             key=lambda b: id_num(b["id"]))
             if b.get("account_id") == aid]
    view = {
        "id": aid,
        "name": acct.get("name"),
        "sponsor": acct.get("sponsor"),
        "created_at": acct.get("created_at"),
        "fundings": list(acct.get("fundings", [])),
        "refunds": list(acct.get("refunds", [])),
        **totals,
        "bonds": bonds,
    }
    if with_scenarios:
        ana = scenario_analysis(st, aid)
        view["pending_ticket_ids"] = ana["ticket_ids"]
        view["worst_obligation_cents"] = ana["worst_obligation_cents"]
        view["worst_outcomes"] = ana["worst_outcomes"]
        view["safe_refundable_cents"] = ana["safe_refundable_cents"]
        view["scenarios"] = _combo_summary(ana["combos"])
    return view


def summary_view(st: dict) -> dict:
    """放进 GET /state 的轻量押金摘要（明细走 /deposit/*）。"""
    accounts = []
    for aid in sorted(st.get("deposit_accounts", {}), key=id_num):
        t = account_totals(st, aid)
        accounts.append({"id": aid,
                         "name": st["deposit_accounts"][aid].get("name"),
                         **{k: t[k] for k in (
                             "funded_cents", "refunded_cents", "claimed_cents",
                             "retained_cents", "refundable_cents",
                             "open_bond_count", "settled_bond_count")}})
    return {"schema": st.get("deposit_schema", DEPOSIT_SCHEMA),
            "seq": st.get("deposit_seq", 0), "accounts": accounts,
            "bond_count": len(st.get("deposit_bonds", {})),
            "claim_count": len(st.get("deposit_claims", {}))}


def state_view(st: dict) -> dict:
    return {
        "schema": st.get("deposit_schema", DEPOSIT_SCHEMA),
        "seq": st.get("deposit_seq", 0),
        "accounts": [account_view(st, aid)
                     for aid in sorted(st.get("deposit_accounts", {}),
                                       key=id_num)],
        "bonds": [bond_view(st, b)
                  for b in sorted(st.get("deposit_bonds", {}).values(),
                                  key=lambda b: id_num(b["id"]))],
        "claims": [dict(c) for c in sorted(
            st.get("deposit_claims", {}).values(), key=lambda c: id_num(c["id"]))],
        "face_log": list(st.get("deposit_face_log", [])),
    }
