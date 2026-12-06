# -*- coding: utf-8 -*-
"""可行性规划器。

背景见 README。本模块只处理“确定世界”：调用方把每一张未决票都假定为一个
确定结果（success 成功 / void 整笔未办），并把该结果落到夹具去向上，构造成
本模块输入的 world。规划器在这个确定世界里搜索一条动作序列，使所有已受理组
完成全部工序、且所有夹具都回到发放台柜上。

动作只有三类（与真实业务一一对应）：
  confirm  确认某组下一道工序（夹具已够用，当场装夹，登记/延后拆卸步）
  take     从某台借走一只该组后续工序用得到、柜上也有的夹具
  return   把一只已到拆卸步的夹具还回它的登记台

完备性论证（为什么只生成这些动作就够）：
1. confirm 不会破坏可行性——提前做工序只会让夹具更早可拆，需要延后拆卸步的
   做法在 confirm 时枚举全部装夹分配，所以“能做就做”不丢解。
2. take 只借后续工序确实出现过的类别，且持有量不超过剩余工序的最大需求量；
   多借无收益（夹具不会凭空变化，只有持有组能还），故不丢解。
3. 还夹具不区分两台（任何台都收），而夹具只能从其实际所在台取走，所以统一
   还回登记台不会让任何取件变得不可能。
4. 只有“某类别仍存在未满足需求”时才生成该类别夹具的归还动作；当所有组工序
   都做完时，余下持有的夹具逐只归还即可到达目标。无需求驱动的归还无收益。
状态空间上界：12 只夹具、6 组、每组 4 步，规模很小，记忆化 DFS 足够。
"""
from __future__ import annotations

from itertools import combinations
from typing import Any

NODE_BUDGET_DEFAULT = 200_000


class PlannerLimit(Exception):
    """搜索节点数超过预算（极小实例下不应发生，出现即由后台转 500）。"""


def _cat_counts(held_by_group: dict[str, list[str]],
                fixtures: dict[str, dict[str, Any]]) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for g, fids in held_by_group.items():
        c: dict[str, int] = {}
        for fid in fids:
            cat = fixtures[fid]["category"]
            c[cat] = c.get(cat, 0) + 1
        counts[g] = c
    return counts


def _clamp_extensions(used_by_cat: dict[str, list[str]],
                      clamp_specs: list[dict[str, Any]]):
    """枚举一道工序内所有合法的“哪些编号夹到第几步”分配。

    yields: {fid: until_step}
    """
    choices: list[tuple[list[str], int]] = []
    for spec in clamp_specs:
        cat = spec["category"]
        qty = spec["qty"]
        until = spec["until_step"]
        pool = used_by_cat.get(cat, [])
        if qty > len(pool):
            return
        choices.append((list(combinations(pool, qty)), until))

    def rec(i: int, acc: dict[str, int]):
        if i == len(choices):
            yield dict(acc)
            return
        opts, until = choices[i]
        for picked in opts:
            nxt = dict(acc)
            for fid in picked:
                # 同一只夹具若被多条夹持规则命中，取更晚的拆卸步
                nxt[fid] = max(nxt.get(fid, -1), until)
            yield from rec(i + 1, nxt)

    yield from rec(0, {})


def solve(world: dict[str, Any], node_budget: int = NODE_BUDGET_DEFAULT) -> dict[str, Any]:
    """在确定世界里求解。

    world 结构：
      fixtures: {fid: {"category": str, "home": station_id}}
      stations: [station_id, ...]
      groups:   {gid: {"steps": [[ {"need": {cat: qty},
                                    "clamp": [{"category","qty","until_step"}]} ]],
                       "progress": int}}
      holding:  {fid: ("station", sid) | ("group", gid)}   # 确定后的归属
      release:  {fid: int}   # 仅组持有夹具：最早可拆下的工序号（1 起）

    返回 {"feasible": True, "actions": [...]} 或
         {"feasible": False, "reason": {...}}
    """
    fixtures = world["fixtures"]
    groups = world["groups"]
    holding = dict(world["holding"])
    release = dict(world.get("release", {}))
    fid_list = sorted(fixtures.keys())
    gids = sorted(groups.keys())
    nsteps = {g: len(groups[g]["steps"]) for g in gids}
    progress = {g: groups[g].get("progress", 0) for g in gids}
    home = {fid: fixtures[fid]["home"] for fid in fid_list}
    cat_of = {fid: fixtures[fid]["category"] for fid in fid_list}

    def state_key(loc, rel, pr):
        loc_t = tuple((fid, loc[fid][0], loc[fid][1]) for fid in fid_list)
        rel_t = tuple(sorted((fid, r) for fid, r in rel.items()
                             if loc[fid][0] == "group" and r is not None))
        pr_t = tuple(sorted(pr.items()))
        return loc_t, rel_t, pr_t

    def is_goal(loc, pr):
        if any(pr[g] != nsteps[g] for g in gids):
            return False
        return all(loc[fid][0] == "station" for fid in fid_list)

    def group_held(loc, g):
        return [fid for fid in fid_list if loc[fid] == ("group", g)]

    def station_stock(loc):
        stock: dict[str, dict[str, int]] = {}
        for fid in fid_list:
            kind, sid = loc[fid]
            if kind == "station":
                c = cat_of[fid]
                stock.setdefault(sid, {})
                stock[sid][c] = stock[sid].get(c, 0) + 1
        return stock

    def gen_actions(loc, rel, pr):
        """生成当前状态下全部“有需求驱动”的候选动作，按 key 去重。"""
        seen = set()
        out = []

        def emit(key, action):
            if key not in seen:
                seen.add(key)
                out.append(action)

        held = {g: group_held(loc, g) for g in gids}
        held_counts = _cat_counts(held, fixtures)
        stock = station_stock(loc)

        # 各剩余工序对各类别的最大需求量（用于约束 take 不借多余夹具）
        max_need: dict[str, dict[str, int]] = {}
        all_remaining_cats: dict[str, set[str]] = {}
        for g in gids:
            mn: dict[str, int] = {}
            cats: set[str] = set()
            for steps in groups[g]["steps"][pr[g]:]:
                for m in steps:
                    for c, q in m["need"].items():
                        cats.add(c)
                        mn[c] = max(mn.get(c, 0), q)
            max_need[g] = mn
            all_remaining_cats[g] = cats

        # 哪些类别仍有未满足需求（驱动归还动作）
        wanted_cats: set[str] = set()
        for g in gids:
            for c, q in max_need[g].items():
                if held_counts.get(g, {}).get(c, 0) < q:
                    wanted_cats.add(c)
        all_done = all(pr[g] == nsteps[g] for g in gids)

        # 动作 1：确认下一道工序
        for g in gids:
            p = pr[g]
            if p >= nsteps[g]:
                continue
            hc = held_counts.get(g, {})
            for m_idx, method in enumerate(groups[g]["steps"][p]):
                need = method["need"]
                if any(hc.get(c, 0) < q for c, q in need.items()):
                    continue
                # 枚举实际用到的编号（持有量可能多于需求量）
                per_cat_used: list[tuple[str, list[tuple[str, ...]]]] = []
                for c, q in sorted(need.items()):
                    pool = [fid for fid in held[g] if cat_of[fid] == c]
                    per_cat_used.append((c, list(combinations(pool, q))))

                def rec_used(i, used_by_cat):
                    if i == len(per_cat_used):
                        for ext in _clamp_extensions(used_by_cat, method.get("clamp", [])):
                            npr = dict(pr)
                            npr[g] = p + 1
                            nrel = dict(rel)
                            for fid, until in ext.items():
                                nrel[fid] = max(nrel.get(fid, 0), until)
                            action = {
                                "type": "confirm", "group": g,
                                "step": p + 1, "method_index": m_idx,
                                "method_name": method.get("name"),
                                "use": {c: list(fids) for c, fids in used_by_cat.items()},
                                "extend": ext,
                            }
                            emit(state_key(loc, nrel, npr), action)
                        return
                    c, opts = per_cat_used[i]
                    for picked in opts:
                        ubc = dict(used_by_cat)
                        ubc[c] = list(picked)
                        rec_used(i + 1, ubc)

                rec_used(0, {})

        # 动作 2：从台上借夹具
        for g in gids:
            p = pr[g]
            if p >= nsteps[g]:
                continue
            for c in sorted(all_remaining_cats[g]):
                if held_counts.get(g, {}).get(c, 0) >= max_need[g][c]:
                    continue  # 持有量已够剩余工序的最大需求，多借无收益
                for sid in sorted(stock):
                    if stock[sid].get(c, 0) <= 0:
                        continue
                    for fid in fid_list:
                        if loc[fid] != ("station", sid) or cat_of[fid] != c:
                            continue
                        nloc = dict(loc)
                        nloc[fid] = ("group", g)
                        nrel = dict(rel)
                        nrel[fid] = p + 1  # 乐观取最早可拆步；后续 confirm 可延后
                        action = {"type": "take", "group": g, "station": sid,
                                  "fixture": fid, "release_step": p + 1}
                        emit(state_key(nloc, nrel, pr), action)

        # 动作 3：归还已可拆的夹具（统一还登记台；见模块头论证第 3 点）
        for g in gids:
            for fid in held[g]:
                r = rel.get(fid)
                removable = r is not None and r <= pr[g]
                if not removable:
                    continue
                if not all_done and cat_of[fid] not in wanted_cats:
                    continue  # 无需求驱动的归还无收益
                nloc = dict(loc)
                nloc[fid] = ("station", home[fid])
                nrel = dict(rel)
                nrel.pop(fid, None)
                action = {"type": "return", "group": g, "station": home[fid],
                          "fixture": fid}
                emit(state_key(nloc, nrel, pr), action)

        return out

    memo: dict = {}
    parent: dict = {}
    onstack: set = set()
    counter = {"n": 0}
    init_key = state_key(holding, release, progress)

    def dfs(loc, rel, pr):
        k = state_key(loc, rel, pr)
        if k in memo:
            return memo[k]
        if is_goal(loc, pr):
            memo[k] = True
            return True
        counter["n"] += 1
        if counter["n"] > node_budget:
            raise PlannerLimit("搜索节点超过预算 %d" % node_budget)
        if k in onstack:
            return False
        onstack.add(k)
        try:
            for action in gen_actions(loc, rel, pr):
                nloc, nrel, npr = _apply(loc, rel, pr, action)
                nk = state_key(nloc, nrel, npr)
                if dfs(nloc, nrel, npr):
                    parent[k] = (action, nk)
                    memo[k] = True
                    return True
            memo[k] = False
            return False
        finally:
            onstack.discard(k)

    def _apply(loc, rel, pr, action):
        nloc, nrel, npr = dict(loc), dict(rel), dict(pr)
        t = action["type"]
        if t == "confirm":
            npr[action["group"]] = pr[action["group"]] + 1
            for fid, until in action["extend"].items():
                nrel[fid] = max(nrel.get(fid, 0), until)
        elif t == "take":
            nloc[action["fixture"]] = ("group", action["group"])
            nrel[action["fixture"]] = action["release_step"]
        else:
            nloc[action["fixture"]] = ("station", action["station"])
            nrel.pop(action["fixture"], None)
        return nloc, nrel, npr

    feasible = dfs(holding, release, progress)
    if feasible:
        actions = []
        k = init_key
        # 由 parent 链重建动作序列
        guard = 0
        while k in parent:
            action, k = parent[k]
            actions.append(action)
            guard += 1
            if guard > 10000:
                raise PlannerLimit("重建动作序列异常")
        return {"feasible": True, "actions": actions}
    return {"feasible": False, "reason": _explain(holding, release, progress,
                                                   groups, fixtures, nsteps)}


def _explain(loc, rel, pr, groups, fixtures, nsteps):
    """不可行时给出初始状态下的等待关系，便于后台在 409 中说明。"""
    waits = []
    blocked = []
    for g in sorted(groups):
        p = pr[g]
        if p >= nsteps[g]:
            continue
        blocked.append(g)
        held_c: dict[str, int] = {}
        for fid, where in loc.items():
            if where == ("group", g):
                c = fixtures[fid]["category"]
                held_c[c] = held_c.get(c, 0) + 1
        for method in groups[g]["steps"][p]:
            for c, q in sorted(method["need"].items()):
                short = q - held_c.get(c, 0)
                if short <= 0:
                    continue
                holders, stations = [], []
                for fid, where in loc.items():
                    if fixtures[fid]["category"] != c:
                        continue
                    if where[0] == "group":
                        info = {"group": where[1], "fixture": fid,
                                "removable": rel.get(fid) is not None
                                and rel[fid] <= pr[where[1]]}
                        holders.append(info)
                    else:
                        stations.append({"station": where[1], "fixture": fid})
                waits.append({"group": g, "category": c, "short": short,
                              "held_by_groups": holders, "at_stations": stations})
    return {"blocked_groups": blocked, "waits": waits}
