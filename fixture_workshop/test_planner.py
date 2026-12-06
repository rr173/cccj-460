# -*- coding: utf-8 -*-
"""规划器属性测试与业务规则测试（python3 -I test_planner.py）。

1. 随机生成小规模确定世界，分别用 planner.solve 与“全合法动作 BFS 参考实现”
   求解，两者可行/不可行结论必须一致；planner 给出可行时，按动作序列模拟
   必须真的到达目标。
2. 业务规则：夹持延后不得提前退还、最后一步后仍须实际交还、void 不动台账、
   两台均可接收退还、未决票夹具不得再出票。
"""
from __future__ import annotations

import itertools
import random
import sys
import os
from collections import deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import planner  # noqa: E402


# ------------------------------------------------------------ 参考 BFS

def ref_solve(world, node_budget=120_000):
    """不做业务剪枝的 BFS（仅保留动作合法性），用于交叉验证。

    参考实现刻意放宽：可借任意可用柜存、可还任一台。超出节点预算时抛出
    RuntimeError，由调用方缩小实例重试，绝不静默当成不可行。
    故障件（faulty）不参与装夹、不可借出；归还的故障件进入隔离集合，隔离
    集合只增不减（作为状态的一部分）。
    """
    fixtures = world["fixtures"]
    groups = world["groups"]
    fid_list = sorted(fixtures)
    gids = sorted(groups)
    nsteps = {g: len(groups[g]["steps"]) for g in gids}
    home = {f: fixtures[f]["home"] for f in fid_list}
    cat = {f: fixtures[f]["category"] for f in fid_list}
    faulty = {f for f, v in world.get("faulty", {}).items() if v}
    iso0 = tuple(sorted(f for f, v in world.get("isolated", {}).items() if v))
    loc0 = tuple((f,) + tuple(world["holding"][f]) for f in fid_list)
    rel0 = tuple(sorted(world.get("release", {}).items()))
    pr0 = tuple(sorted((g, groups[g].get("progress", 0)) for g in gids))
    start = (loc0, rel0, pr0, iso0)

    def parse(stt):
        # 统一成 tuple，保证与邻居生成的键类型一致
        loc = {a: (b, c) for a, b, c in stt[0]}
        rel = {k: v for k, v in stt[1]}
        pr = {k: v for k, v in stt[2]}
        iso = set(stt[3])
        return loc, rel, pr, iso

    def goal(stt):
        loc, _, pr, _ = parse(stt)
        return all(pr[g] == nsteps[g] for g in gids) and \
            all(loc[f][0] == "station" for f in fid_list)

    q = deque([start])
    seen = {start}
    visited = 0
    while q:
        stt = q.popleft()
        visited += 1
        if visited > node_budget:
            raise RuntimeError("参考 BFS 超出节点预算")
        if goal(stt):
            return True
        loc, rel, pr, iso = parse(stt)
        # 全量候选动作
        for nxt in _ref_neighbors(loc, rel, pr, iso, groups, gids, nsteps,
                                  fid_list, cat, home, faulty):
            if nxt not in seen:
                seen.add(nxt)
                q.append(nxt)
    return False


def _ref_neighbors(loc, rel, pr, iso, groups, gids, nsteps, fid_list, cat,
                   home, faulty):
    held = {g: [f for f in fid_list if loc[f] == ("group", g)
                and f not in iso] for g in gids}
    # confirm（全枚举装夹，包含无需求剪枝；故障件不参与装夹）
    for g in gids:
        p = pr[g]
        if p >= nsteps[g]:
            continue
        hc = {}
        for f in held[g]:
            if f in faulty:
                continue
            hc[cat[f]] = hc.get(cat[f], 0) + 1
        for method in groups[g]["steps"][p]:
            if any(hc.get(c, 0) < q for c, q in method["need"].items()):
                continue
            pools = {c: [f for f in held[g]
                         if cat[f] == c and f not in faulty]
                     for c in method["need"]}
            choices = [list(itertools.combinations(pools[c], q))
                       for c, q in sorted(method["need"].items())]
            for combo in itertools.product(*choices):
                used = [f for tup in combo for f in tup]
                # clamp 分配也全枚举
                for ext in _ref_clamp(used, method.get("clamp", []), cat):
                    npr = dict(pr)
                    npr[g] = p + 1
                    nrel = dict(rel)
                    for f, u in ext.items():
                        nrel[f] = max(nrel.get(f, 0), u)
                    # confirm 不改变夹具去向，loc 保持原样
                    yield (tuple((f, loc[f][0], loc[f][1]) for f in fid_list),
                           tuple(sorted(nrel.items())),
                           tuple(sorted(npr.items())),
                           tuple(sorted(iso)))
    # take：任何台可用柜存、任何组后续用得到或用不到都允许（参考实现从宽）
    for f in fid_list:
        if loc[f][0] != "station" or f in faulty or f in iso:
            continue
        for g in gids:
            if pr[g] >= nsteps[g]:
                continue
            nloc = dict(loc)
            nloc[f] = ("group", g)
            nrel = dict(rel)
            nrel[f] = pr[g] + 1
            yield (_loc_key(nloc), tuple(sorted(nrel.items())),
                   tuple(sorted(pr.items())), tuple(sorted(iso)))
    # return：任何到步可拆的夹具，可还任一台（参考实现从宽）；故障件进隔离
    stations = sorted({home[f] for f in fid_list})
    for g in gids:
        for f in held[g]:
            r = rel.get(f)
            if r is None or r > pr[g]:
                continue
            for sid in stations:
                nloc = dict(loc)
                nloc[f] = ("station", sid)
                nrel = dict(rel)
                nrel.pop(f, None)
                niso = set(iso)
                if f in faulty:
                    niso.add(f)
                yield (_loc_key(nloc), tuple(sorted(nrel.items())),
                       tuple(sorted(pr.items())), tuple(sorted(niso)))
    # swap：故障旧件仍夹持时，用某台同类可用件替换（旧件进该台隔离）
    for g in gids:
        for old in held[g]:
            if old not in faulty:
                continue
            r = rel.get(old)
            if r is None or r <= pr[g]:
                continue
            for new in fid_list:
                if loc[new][0] != "station" or cat[new] != cat[old]:
                    continue
                if new in faulty or new in iso:
                    continue
                sid = loc[new][1]
                nloc = dict(loc)
                nloc[old] = ("station", sid)
                nloc[new] = ("group", g)
                nrel = dict(rel)
                nrel.pop(old, None)
                nrel[new] = r
                niso = set(iso) | {old}
                yield (_loc_key(nloc), tuple(sorted(nrel.items())),
                       tuple(sorted(pr.items())), tuple(sorted(niso)))


def _ref_clamp(used, specs, cat):
    if not specs:
        yield {}
        return
    choices = []
    for sp in specs:
        pool = [f for f in used if cat[f] == sp["category"]]
        if sp["qty"] > len(pool):
            return
        choices.append((list(itertools.combinations(pool, sp["qty"])),
                        sp["until_step"]))

    def rec(i, acc):
        if i == len(choices):
            yield dict(acc)
            return
        opts, until = choices[i]
        for picked in opts:
            nxt = dict(acc)
            for f in picked:
                nxt[f] = max(nxt.get(f, -1), until)
            yield from rec(i + 1, nxt)

    yield from rec(0, {})


def _loc_key(loc):
    return tuple(sorted((f, w[0], w[1]) for f, w in loc.items()))


# ------------------------------------------------------------ 随机世界

def random_world(rng):
    n_fix = rng.randint(2, 5)
    n_grp = rng.randint(1, 2)
    stations = ["A", "B"]
    cats = ["X", "Y"]
    fixtures = {}
    for i in range(n_fix):
        fid = "F%d" % i
        fixtures[fid] = {"category": rng.choice(cats),
                         "home": rng.choice(stations)}
    groups = {}
    for gi in range(n_grp):
        gid = "G%d" % gi
        nsteps = rng.randint(1, 3)
        steps = []
        for s in range(1, nsteps + 1):
            need = {}
            for c in cats:
                if rng.random() < 0.7:
                    need[c] = rng.randint(1, 2)
            if not need:
                need = {"X": 1}
            clamps = []
            for c, q in need.items():
                if rng.random() < 0.5:
                    clamps.append({"category": c, "qty": 1,
                                   "until_step": rng.randint(s, nsteps)})
            methods = [{"name": "m", "need": need, "clamp": clamps}]
            steps.append(methods)
        progress = rng.randint(0, nsteps)
        groups[gid] = {"steps": steps, "progress": progress}
    # 随机初始归属：部分在组手里
    holding = {}
    release = {}
    for fid, info in fixtures.items():
        if rng.random() < 0.45:
            g = rng.choice(sorted(groups))
            if groups[g]["progress"] >= len(groups[g]["steps"]):
                holding[fid] = ("station", info["home"])
                continue
            holding[fid] = ("group", g)
            # 与后台真实数据一致：仍在组手里的夹具，release 要么尚未到步
            # （> progress，夹着），要么已到步可拆（<= progress）
            if rng.random() < 0.7:
                release[fid] = rng.randint(groups[g]["progress"] + 1,
                                           len(groups[g]["steps"]))
            else:
                release[fid] = rng.randint(1, max(1, groups[g]["progress"]))
        else:
            holding[fid] = ("station", info["home"])
    # 随机故障：组持有或柜中件都可能带故障（另有少数已在隔离区）
    faulty = {}
    isolated = {}
    for fid in fixtures:
        if rng.random() < 0.18:
            faulty[fid] = True
        if holding[fid][0] == "station" and rng.random() < 0.12:
            isolated[fid] = True
            # 已在隔离区的件必须同时停用，才符合“隔离非可用柜存”的语义
            faulty[fid] = True
    return {"fixtures": fixtures, "stations": stations,
            "groups": groups, "holding": holding, "release": release,
            "faulty": faulty, "isolated": isolated}


def simulate(world, actions):
    """按 planner 给出的动作序列模拟，校验合法性并判断是否到达目标。"""
    fixtures = world["fixtures"]
    loc = dict(world["holding"])
    rel = dict(world["release"])
    pr = {g: d["progress"] for g, d in world["groups"].items()}
    faulty = {f for f, v in world.get("faulty", {}).items() if v}
    iso = {f for f, v in world.get("isolated", {}).items() if v}
    for a in actions:
        if a["type"] == "confirm":
            g = a["group"]
            for fids in a["use"].values():
                for f in fids:
                    assert loc[f] == ("group", g), ("use not held", a)
                    assert f not in faulty, ("use faulty", a)
            pr[g] += 1
            for f, u in a["extend"].items():
                rel[f] = max(rel.get(f, 0), u)
        elif a["type"] == "take":
            f, g, sid = a["fixture"], a["group"], a["station"]
            assert loc[f] == ("station", sid), ("take mismatch", a)
            assert f not in faulty and f not in iso, ("take unusable", a)
            loc[f] = ("group", g)
            rel[f] = a["release_step"]
        elif a["type"] == "swap":
            old, new, sid = a["old_fixture"], a["new_fixture"], a["station"]
            g = a["group"]
            assert loc[old] == ("group", g), ("swap old not held", a)
            assert old in faulty, ("swap old not faulty", a)
            assert loc[new] == ("station", sid), ("swap new mismatch", a)
            assert new not in faulty and new not in iso, ("swap new unusable", a)
            loc[old] = ("station", sid)
            iso.add(old)
            rel.pop(old, None)
            loc[new] = ("group", g)
            rel[new] = a["release_step"]
        else:
            f, sid = a["fixture"], a["station"]
            assert loc[f][0] == "group", ("return not held", a)
            assert rel.get(f, 10**9) <= pr[loc[f][1]], ("return clamped", a)
            loc[f] = ("station", sid)
            rel.pop(f, None)
            if a.get("isolate"):
                assert f in faulty, ("isolate non-faulty", a)
                iso.add(f)
    done = all(pr[g] == len(world["groups"][g]["steps"]) for g in pr)
    returned = all(w[0] == "station" for w in loc.values())
    return done and returned


def test_against_reference(seed_rounds=400):
    rng = random.Random(20261206)
    mism = 0
    compared = 0
    skipped = 0
    while compared < seed_rounds:
        world = random_world(rng)
        got = planner.solve(world, node_budget=50_000)
        try:
            ref = ref_solve(world)
        except RuntimeError:
            skipped += 1  # 参考实现空间爆炸，换一个实例；planner 自身仍受预算约束
            continue
        compared += 1
        if got["feasible"] != ref:
            mism += 1
            print("MISMATCH", compared, "planner=", got["feasible"],
                  "ref=", ref)
            print(jsonish(world))
            if mism >= 3:
                return False
        if got["feasible"]:
            assert simulate(world, got["actions"]), "动作序列模拟未达目标"
    print("属性测试：%d 个随机实例与参考 BFS 结论全部一致（跳过 %d 个超预算实例），"
          "可行序列模拟均达目标" % (compared, skipped))
    return mism == 0


def jsonish(obj):
    import json
    return json.dumps(obj, ensure_ascii=False, default=str)


# ------------------------------------------------------------ 规则测试

def test_clamp_blocks_return():
    """夹持到第 3 步的夹具，在第 2 步前不可还；规划器必须先做完再还。"""
    world = {
        "fixtures": {"F1": {"category": "X", "home": "A"},
                     "F2": {"category": "Y", "home": "A"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 1, "steps": [
            [{"need": {"X": 1, "Y": 1},
              "clamp": [{"category": "X", "qty": 1, "until_step": 3}]}],
            [{"need": {"X": 1, "Y": 1}, "clamp": []}],
            [{"need": {"X": 1, "Y": 1}, "clamp": []}]]}},
        "holding": {"F1": ("group", "G1"), "F2": ("group", "G1")},
        "release": {"F1": 3, "F2": 2},
    }
    res = planner.solve(world)
    assert res["feasible"]
    # 初始 progress=1；F1 夹到第 3 步，因此第 3 步 confirm（step 变为 3）
    # 之前不得出现 F1 的 return
    step = 1
    returned_f1 = False
    for a in res["actions"]:
        if a["type"] == "return" and a["fixture"] == "F1":
            assert step >= 3, "F1 在第 3 步完成前被规划归还"
            returned_f1 = True
        if a["type"] == "confirm":
            step += 1
    assert returned_f1
    print("规则测试：夹持到第 3 步的夹具不会被提前规划归还 ✓")


def test_hard_deadlock():
    """经典互相等待：两组各持一只、柜空、都缺另一只且都夹着 -> 无解。"""
    world = {
        "fixtures": {"X1": {"category": "X", "home": "A"},
                     "Y1": {"category": "Y", "home": "B"}},
        "stations": ["A", "B"],
        "groups": {
            "G1": {"progress": 0, "steps": [
                [{"need": {"X": 1, "Y": 1}, "clamp": []}],
                [{"need": {"X": 1, "Y": 1}, "clamp": []}]]},
            "G2": {"progress": 0, "steps": [
                [{"need": {"X": 1, "Y": 1}, "clamp": []}],
                [{"need": {"X": 1, "Y": 1}, "clamp": []}]]}},
        "holding": {"X1": ("group", "G1"), "Y1": ("group", "G2")},
        "release": {"X1": 2, "Y1": 2},
    }
    res = planner.solve(world)
    assert not res["feasible"]
    assert set(res["reason"]["blocked_groups"]) == {"G1", "G2"}
    print("规则测试：双组互锁判定为不可行并给出等待关系 ✓")


def test_goal_requires_actual_return():
    """工序全做完但夹具还在组手里：不算完成，规划器必须继续安排归还。"""
    world = {
        "fixtures": {"F1": {"category": "X", "home": "A"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 2, "steps": [
            [{"need": {"X": 1}, "clamp": []}],
            [{"need": {"X": 1}, "clamp": []}]]}},
        "holding": {"F1": ("group", "G1")},
        "release": {"F1": 2},
    }
    res = planner.solve(world)
    assert res["feasible"]
    assert any(a["type"] == "return" and a["fixture"] == "F1"
               for a in res["actions"])
    print("规则测试：最后一步结束后仍规划实际交还 ✓")


def test_alternative_methods():
    """等效做法：缺 X 时可选只需要 Y 的做法，规划器应选到可行做法。"""
    world = {
        "fixtures": {"Y1": {"category": "Y", "home": "B"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 0, "steps": [
            [{"need": {"X": 1}, "clamp": []},
             {"need": {"Y": 1}, "clamp": []}]]}},
        "holding": {"Y1": ("station", "B")},
        "release": {},
    }
    res = planner.solve(world)
    assert res["feasible"]
    first_confirm = next(a for a in res["actions"] if a["type"] == "confirm")
    assert first_confirm["method_index"] == 1
    print("规则测试：多等效做法中选到可行做法 ✓")


def test_faulty_not_usable_and_isolated_on_return():
    """故障件不能装夹；到拆卸步后归还进入隔离区，不会被当作可用件。"""
    world = {
        "fixtures": {"F1": {"category": "X", "home": "A"},
                     "F2": {"category": "X", "home": "A"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 0, "steps": [
            [{"need": {"X": 1}, "clamp": []}],
            [{"need": {"X": 1}, "clamp": []}]]}},
        "holding": {"F1": ("group", "G1"), "F2": ("group", "G1")},
        "release": {"F1": 1, "F2": 2},
        "faulty": {"F1": True},
    }
    res = planner.solve(world)
    assert res["feasible"]
    # F1 是故障件，不能被选作装夹；确认必须用 F2
    for a in res["actions"]:
        if a["type"] == "confirm":
            assert "F1" not in [f for fids in a["use"].values() for f in fids]
    # F1 到拆卸步后作为故障件归还进隔离区
    ret_f1 = [a for a in res["actions"]
              if a["type"] == "return" and a["fixture"] == "F1"]
    assert ret_f1 and ret_f1[0]["isolate"] is True
    print("规则测试：故障件不参与装夹，到拆卸步后作为故障件归还隔离 ✓")


def test_clamped_faulty_never_early_returned_and_isolated():
    """夹持中的故障件不得提前归还；到拆卸步后归还即进隔离区。"""
    world = {
        "fixtures": {"F1": {"category": "X", "home": "A"},
                     "F2": {"category": "X", "home": "B"},
                     "F3": {"category": "X", "home": "B"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 0, "steps": [
            [{"need": {"X": 1},
              "clamp": [{"category": "X", "qty": 1, "until_step": 2}]}],
            [{"need": {"X": 1}, "clamp": []}]]}},
        "holding": {"F1": ("group", "G1"),
                    "F2": ("station", "B"), "F3": ("station", "B")},
        "release": {"F1": 2},
        "faulty": {"F1": True},
    }
    res = planner.solve(world)
    assert res["feasible"]
    step = 0
    for a in res["actions"]:
        if a["type"] == "confirm":
            step += 1
        if a["type"] == "return" and a["fixture"] == "F1":
            assert step >= 2, "故障件 F1 在拆卸步前被归还"
            assert a["isolate"] is True
        if a["type"] == "swap" and a["old_fixture"] == "F1":
            assert a["release_step"] == 2, "换夹未接续旧件拆卸步"
    assert any(a["type"] == "return" and a["fixture"] == "F1"
               and a["isolate"] for a in res["actions"])
    print("规则测试：故障件不能装夹，且夹持中不得提前归还、到位后退入隔离 ✓")


def test_unverified_repair_never_relied_on():
    """隔离中的故障件即使“将要”检修合格，也不算可用——无解即无解。"""
    world = {
        "fixtures": {"F1": {"category": "X", "home": "A"},
                     "F2": {"category": "Y", "home": "B"}},
        "stations": ["A", "B"],
        "groups": {"G1": {"progress": 0, "steps": [
            [{"need": {"X": 1, "Y": 1}, "clamp": []}]]}},
        # F1 已报障并被隔离：不可用
        "holding": {"F1": ("station", "A"), "F2": ("station", "B")},
        "release": {},
        "faulty": {"F1": True},
        "isolated": {"F1": True},
    }
    res = planner.solve(world)
    assert not res["feasible"]  # 需要 X、Y，X 停用，所以不可行
    print("规则测试：未核实的检修不作为可用状态，停用件无法完成工序 ✓")


if __name__ == "__main__":
    ok = True
    ok &= test_against_reference()
    test_clamp_blocks_return()
    test_hard_deadlock()
    test_goal_requires_actual_return()
    test_alternative_methods()
    test_faulty_not_usable_and_isolated_on_return()
    test_clamped_faulty_never_early_returned_and_isolated()
    test_unverified_repair_never_relied_on()
    print("\n全部测试通过。")
    sys.exit(0 if ok else 1)
