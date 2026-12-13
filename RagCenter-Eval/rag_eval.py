"""RagCenter 检索评测起步版。无参数运行内置合成例子，无网络请求。"""
import argparse
import hashlib
import http.client
import json
import math
import os
import random
import statistics
import time
from pathlib import Path

MODES = ("dense", "bm25", "hybrid")
GAIN = {0: 0, 1: 0, 2: 1, 3: 3}

def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def read(path):
    return json.loads(path.read_text(encoding="utf-8"))

def check(condition, message):
    if not condition:
        raise ValueError(message)

def demo():
    question = "观看时长增加带来广告曝光增长，哪些广告策略值得迁移？"
    labels = [
        ("a", "S01", 3, "对深度观看用户动态调整广告间隔，复验显示有效曝光增加。"),
        ("a2", "S01", 3, "同一实验的复盘也支持按观看深度调整广告间隔。"),
        ("b", "S02", 2, "根据会话进度选择下一次广告插入时机，缺少长期留存结论。"),
        ("c", "S03", 3, "长会话分段控制曝光上限，复验确认有效曝光增加。"),
        ("d", "", 1, "内容推荐算法提升了观看时长。"),
        ("e", "", 0, "登录页样式调整。"),
        ("f", "", 0, "调整支付异常提示。"),
    ]
    gold = {"E01": {"query": question, "extra_positives": {},
                    "judgments": {r: {"strategy_id": s, "grade": g, "excerpt": x}
                                  for r, s, g, x in labels}}}
    results = {}
    for mode, top5, top20 in [
        ("dense", "d a a2 e b", "d a a2 e b f"),
        ("bm25", "e d c f b", "e d c f b"),
        ("hybrid", "a a2 b d c", "a b a2 d c e f")
    ]:
        results[mode] = {"5": {"refs": top5.split()}, "20": {"refs": top20.split()}}
    return {"snapshot": "合成演示", "demo": True, "modes": MODES,
            "cases": {"E01": results}}, gold

def fetch(port, kb, query, mode, k):
    # 仅访问本机 API。不读取 .env，不记录身份凭据，不跟随重定向。
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=45)
    headers = {"Content-Type": "application/json"}
    token = os.environ.get("RAG_EVAL_FEISHU_TOKEN")
    if token:
        headers["X-Feishu-User-Access-Token"] = token
    data = {"knowledge_base_id": kb, "mode": mode, "query": query, "top_k": k, "rerank": False}
    try:
        start = time.perf_counter()
        conn.request("POST", "/api/v1/rag/retrieve", json.dumps(data).encode(), headers)
        response = conn.getresponse()
        body = response.read()
        ms = round(1000 * (time.perf_counter() - start), 2)
        if response.status != 200:
            return {"error": f"HTTP {response.status}"}, {}
        payload = json.loads(body)["data"]
        check(payload["mode"] == mode and payload["top_k"] == k and
              payload["knowledge_base_id"] == kb and payload["rerank"] is False and
              len(payload["items"]) <= k, "请求与返回参数不符")
        refs, rows = [], {}
        for item in payload["items"]:
            txt = item["content"]
            hash_id = hashlib.sha256(txt.encode("utf-8")).hexdigest()[:16]
            ref = f'{item["document_id"]}/{item["chunk_index"]}/{hash_id}'
            refs.append(ref)
            rows[ref] = txt
        check(len(set(refs)) == len(refs), "结果存在重复分块")
        return {"refs": refs, "ms": ms}, rows
    except (OSError, http.client.HTTPException, KeyError, ValueError, TypeError) as exc:
        return {"error": type(exc).__name__}, {}
    finally:
        conn.close()

def collect(a):
    questions = read(a.queries)
    check(a.kb > 0 and 1 <= a.port <= 65535 and a.snapshot.strip(), "知识库、端口或快照标记无效")
    check(isinstance(questions, dict) and questions and all(
        isinstance(q, str) and q.strip() and key.strip() for key, q in questions.items()),
        "查询文件格式应为非空的 case_id 到查询文本的 JSON 对象")
    a.out.mkdir(mode=0o700, parents=True, exist_ok=False)
    runs = {"snapshot": a.snapshot, "kb": a.kb, "demo": False, "modes": MODES, "cases": {}}
    gold = {}
    rng = random.Random(42)
    for case, query in questions.items():
        entries, pool = {m: {} for m in MODES}, {}
        jobs = [(m, k) for m in MODES for k in (5, 20)]
        rng.shuffle(jobs)
        for mode, k in jobs:
            entry, docs = fetch(a.port, a.kb, query, mode, k)
            entries[mode][str(k)] = entry
            pool.update(docs)
            if "error" in entry:
                print(case, mode, k, entry["error"])
        refs = sorted(pool)
        rng.shuffle(refs)
        rows = {}
        for ref in refs:
            rows[ref] = {"strategy_id": "", "grade": None}
            if a.include_text:
                rows[ref]["excerpt"] = pool[ref]
        runs["cases"][case] = entries
        gold[case] = {"query": query, "extra_positives": {}, "judgments": rows}
        print(case, "待标注分块数", len(rows))
    dump(a.out / "runs.json", runs)
    dump(a.out / "labels.json", gold)
    print("已生成 runs.json 和 labels.json。先排查失败请求，再盲标 labels.json。")

def prepare(case, data, labels, modes):
    rows = labels["judgments"]
    best = dict(labels["extra_positives"])
    for key, grade in best.items():
        check(key.strip() and type(grade) is int and grade in (2, 3), f"{case} 额外正例无效")
    for key, item in rows.items():
        grade, strategy = item["grade"], item["strategy_id"].strip()
        check(type(grade) is int and grade in GAIN, f"{case} {key} 仍需标注 0 至 3 分")
        if grade >= 2:
            check(strategy, f"{case} {key} 缺少 strategy_id")
            best[strategy] = max(best.get(strategy, 0), grade)
    for mode in modes:
        for k in ("5", "20"):
            rec = data[mode][k]
            if "error" not in rec:
                check(len(rec["refs"]) <= int(k) and set(rec["refs"]) <= rows.keys(),
                      f"{case} {mode} 结果未标全或长度无效")
    return best

def rank_scores(refs, rows):
    ids, gains = set(), []
    for ref in refs:
        item = rows[ref]
        s, g = item["strategy_id"].strip(), item["grade"]
        if g >= 2 and s not in ids:
            ids.add(s)
            gains.append(GAIN[g])
        else:
            gains.append(0)
    return ids, gains

def dcg(gains):
    return sum(v / math.log2(i + 2) for i, v in enumerate(gains[:5]))

def avg(values):
    return f"{statistics.mean(values):.3f}" if values else "—"

def report(run, gold):
    modes, cases = run["modes"], run["cases"]
    check(cases and cases.keys() == gold.keys(), "查询集与标签集不匹配")
    best = {c: prepare(c, v, gold[c], modes) for c, v in cases.items()}
    # 失败不作零分。只在三个方案的两档请求均成功的共同样本上比较质量。
    valid = [c for c, v in cases.items() if all(
        "error" not in v[m][k] for m in modes for k in ("5", "20"))]
    scored = [c for c in valid if best[c]]
    no_pos = [c for c in valid if not best[c]]
    text = ["# RagCenter 检索评测", "",
            "合成样例，仅作计分演示。" if run["demo"] else "本机接口回放，使用人工标签。",
            f"快照 {run['snapshot']}，共 {len(cases)} 题。纳入质量对比 {len(scored)} 题，"
            f"无已知可读正例 {len(no_pos)} 题，因任一请求失败排除 {len(cases)-len(valid)} 题。", "",
            "| 模式 | 已知正例 Recall@20 | 去重 Precision@5 | 业务 nDCG@5 | 平均有效策略数@5 | Top5 P95 (ms) | 失败请求 / 总请求 |",
            "|---|---:|---:|---:|---:|---:|---:|"]
    detail = ["", "## 逐题检查", "", "| 用例 | 模式 | 前五命中的不同策略 | Top20 漏掉的已知策略 | 前五有效策略数 |",
              "|---|---|---|---|---:|"]
    for mode in modes:
        r, p, n, counts, times = [], [], [], [], []
        errors = 0
        for case, data in cases.items():
            entry = data[mode]
            errors += sum("error" in entry[k] for k in ("5", "20"))
            if "ms" in entry["5"]:
                times.append(entry["5"]["ms"])
            if case not in scored:
                continue
            rows = gold[case]["judgments"]
            ids5, gains = rank_scores(entry["5"]["refs"], rows)
            ids20, _ = rank_scores(entry["20"]["refs"], rows)
            ideal = sorted((GAIN[g] for g in best[case].values()), reverse=True)
            r.append(len(ids20) / len(best[case]))
            p.append(len(ids5) / 5)
            n.append(dcg(gains) / dcg(ideal))
            counts.append(len(ids5))
            found = ", ".join(sorted(ids5)) or "—"
            missing = ", ".join(sorted(set(best[case]) - ids20)) or "—"
            detail.append(f"| {case} | {mode} | {found} | {missing} | {len(ids5)} |")
        latency = f"{sorted(times)[math.ceil(.95 * len(times)) - 1]:.1f}" if times else "—"
        text.append(f"| {mode} | {avg(r)} | {avg(p)} | {avg(n)} | {avg(counts)} | "
                    f"{latency} | {errors} / {2*len(cases)} |")
    if no_pos:
        detail.extend(["", "无已知正例，另行核对是否需要拒绝推荐的用例为 " + ", ".join(no_pos)])
    if len(valid) != len(cases):
        detail.extend(["", "请先检查 runs.json 中的失败请求，当前质量比较存在样本缺失。"])
    return "\n".join(text + detail) + "\n"

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd")
    c = sub.add_parser("collect", help="仅显式执行时会调用本地 RagCenter 检索服务")
    c.add_argument("queries", type=Path)
    c.add_argument("--kb", type=int, required=True)
    c.add_argument("--snapshot", required=True)
    c.add_argument("--out", type=Path, required=True)
    c.add_argument("--port", type=int, default=8000)
    c.add_argument("--include-text", action="store_true", help="标注文件另存已授权结果全文，默认关闭")
    s = sub.add_parser("score", help="读取同一轮的 runs.json 和 labels.json 离线计分")
    s.add_argument("directory", type=Path)
    a = parser.parse_args()
    if a.cmd == "collect":
        collect(a)
    elif a.cmd == "score":
        result = report(read(a.directory / "runs.json"), read(a.directory / "labels.json"))
        (a.directory / "report.md").write_text(result, encoding="utf-8")
        print(result)
    else:
        print(report(*demo()))

if __name__ == "__main__":
    try:
        main()
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise SystemExit(f"评测未完成，{exc}") from None
