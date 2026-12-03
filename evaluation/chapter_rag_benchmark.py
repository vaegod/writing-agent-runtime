"""Reproducible cross-chapter retrieval benchmark over synthetic manuscript passages."""

import argparse
import json
from pathlib import Path
from statistics import quantiles
from tempfile import TemporaryDirectory

from agent_runtime.v2.chapter_retrieval import ChapterRetriever, LOCAL_BGE_MODEL, local_bge_embeddings
from agent_runtime.v2.store import Store


# Each clue has an exact-entity query and a paraphrased query. Neither query
# contains the full answer; annotations are tied to the actual source span.
CLUES = (
    ("林覃把唯一的黄铜封签藏进雨衣内袋，始终没交给周岚。", "林覃 黄铜封签", "谁保管着那枚金属验货凭据"),
    ("许梨从十四点起在北岸灯房守了半小时，门禁没有离场记录。", "许梨 北岸灯房", "午后两点是谁一直待在港口灯塔"),
    ("孟禾发现白瓷水杯的底圈有一道缺口，决定留在窗边作记号。", "孟禾 白瓷水杯", "窗台上那只饮水容器靠什么特征辨认"),
    ("柜台里的纸质清单经陈斐封存，夹在蓝皮账册的末页。", "陈斐 蓝皮账册", "用来清点物件的文件被收到哪一本册子里"),
    ("大雾封航前戚原把救生艇调到西侧坡道，东岸无人接应。", "戚原 西侧坡道", "停航后用于水上逃生的小船被移到了什么地方"),
    ("冯青约定见面时敲门两短一长，取消原来三声连敲的办法。", "冯青 两短一长", "接头的人要发出什么节奏的暗号"),
    ("三号仓温度记录器的电池早在周一被换掉，备用件还锁在铁柜。", "三号仓 温度记录器", "冷库传感器是什么时候更换电源的"),
    ("程子岩把黑色行李箱托付给曲衡，取件凭证背面有一颗红星。", "程子岩 黑色行李箱", "寄存旅行箱的领取票上画着什么记号"),
    ("南巷的旧井已经封填，沈蔚另从墙脚的通风口递出了信。", "沈蔚 旧井", "地道不能通行之后书信改从哪里送出"),
    ("高桐听见医生把药量从两粒改成一粒，并在白色便签上记下。", "高桐 白色便签", "医嘱调整后每次应该吃几片"),
    ("银色手表慢了整整七分钟，季然用车站的挂钟校准了指针。", "季然 银色手表", "便携计时器和车站钟相差多少"),
    ("旧暖炉的开关顺时针转到底会熄火，贺钧提醒蒋苇别按新炉的习惯。", "贺钧 旧暖炉", "那件取暖设备旋钮转到头时会怎么样"),
)

DISTRACTORS = (
    "值班员在挂钟下翻仓库登记表，逐项核对温度、车辆到站时刻和柜台签名。",
    "墙边的蓝皮台账登记了纸盒、水杯、封条和候船室门锁，里面没有寄存明细。",
    "安排岗员给出入口贴记号，要求送货时经过北岸岗亭并在仓门敲三下。",
    "旧码头发来风浪预警，东坡的维修船撤走了，救生设备仍按当天安排清点。",
    "铁柜旁放着便签和行李牌，柜门上记有备件编号，清洁人员暂未打开发放。",
    "窗外旧炉子冒烟，附近的风口被挡住了，车站广播正在报告班次变更。",
)

MODES = ("bm25", "vector", "hybrid")


def fixture():
    chapters, cases = [], []
    for index, (clue, exact, paraphrase) in enumerate(CLUES):
        number = len(chapters) + 1
        background = DISTRACTORS[index % len(DISTRACTORS)]
        alternative = DISTRACTORS[(index + 2) % len(DISTRACTORS)]
        chapters.append(dict(number=number, text="\n".join([background, clue, alternative])))
        chapters.append(dict(number=number + 1, text="\n".join([alternative, background])))
        for kind, query in (("exact", exact), ("paraphrase", paraphrase)):
            cases.append(dict(id=f"{index + 1:02d}-{kind}", kind=kind, query=query,
                              chapter=number, paragraph=2, quote=clue))
    return dict(id="synthetic-history", chapters=chapters, facts=[]), cases


def evaluate(retriever, revision, cases, modes=MODES):
    book = {"id": "synthetic-eval"}
    boundary = len(revision["chapters"]) + 1
    results = {}
    for mode in modes:
        # Exclude model loading, indexing and the first query from warm latency.
        warm = retriever.search(book, revision, [cases[0]["query"]], before_chapter=boundary, mode=mode)
        if warm["mode"] != mode:
            raise RuntimeError(f"{mode} unavailable: {warm['mode']}")
        rows = []
        for case in cases:
            found = retriever.search(book, revision, [case["query"]], before_chapter=boundary, mode=mode)
            if found["mode"] != mode:
                raise RuntimeError(f"{mode} unavailable for {case['id']}: {found['mode']}")
            rank = next((rank for rank, hit in enumerate(found["hits"], 1)
                         if hit["chapter"] == case["chapter"] and
                         hit["paragraph"] <= case["paragraph"] <= hit["paragraph_end"] and
                         case["quote"] in hit["content"]), None)
            rows.append(dict(id=case["id"], kind=case["kind"], rank=rank,
                             elapsed_ms=found["elapsed_ms"], hits=[
                                 dict(chapter=item["chapter"], paragraph=item["paragraph"], chunk_id=item["chunk_id"])
                                 for item in found["hits"]
                             ]))
        results[mode] = dict(
            total=len(rows), hits_at_5=sum(row["rank"] is not None for row in rows),
            mrr_at_5=round(sum(1 / row["rank"] for row in rows if row["rank"]) / len(rows), 4),
            retrieval_p95_ms=round(quantiles([row["elapsed_ms"] for row in rows], n=20, method="inclusive")[-1], 3),
            rows=rows,
        )
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="Write the evaluation JSON")
    parser.add_argument("--lexical-only", action="store_true", help="Run BM25 without the optional local BGE dependency")
    args = parser.parse_args()
    revision, cases = fixture()
    with TemporaryDirectory(prefix="chapter-rag-bench-") as root:
        store = Store(Path(root))
        if args.lexical_only:
            retriever, modes = ChapterRetriever(store), ("bm25",)
        else:
            retriever = ChapterRetriever(store, embed=local_bge_embeddings, model_key=LOCAL_BGE_MODEL)
            modes = MODES
        results = evaluate(retriever, revision, cases, modes)
    report = dict(dataset="synthetic_history_v1", chapter_count=len(revision["chapters"]),
                  query_count=len(cases), embedding_model=None if args.lexical_only else LOCAL_BGE_MODEL, modes=results)
    if args.out:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for name, row in results.items():
        print(f"{name}: {row['hits_at_5']}/{row['total']} Hit@5, MRR@5 {row['mrr_at_5']}, warm P95 {row['retrieval_p95_ms']} ms")


if __name__ == "__main__":
    main()
