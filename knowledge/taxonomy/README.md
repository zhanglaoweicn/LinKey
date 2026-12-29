# 课程知识图谱补充索引（knowledge/taxonomy/topics.json）

从 `cn-math-taxonomy` 的数学 / 物理知识点、先修关系与课标条目提炼出的**运行时只读元数据**，供生成链路做补充参考，不替换现有知识卡与知识地图。

## 文件

- `topics.json`：1,152 个知识点（数学 883、物理 269）。
  - `id / subject / name / domain / grade / grade_label / semester / chapter / type`
  - `description / mastery_criteria`
  - `prerequisites[]`（`id/name/strength/reason`，仅先修名与理由）
  - `standards[]`（最多 2 条课标条文摘要 + `confidence`）
  - `math_links[]`（物理点用到的数学知识点，最多 3 条）
  - **不含题库题干/答案**：运行时注入块不可能泄入题库答案。

## 使用边界

- 仅在 `teaching_block()` **未命中内置知识卡**时，追加知识点范围、掌握检查点、课标范围参考；
- 仅在 `prerequisite_lesson_block()` 的 kgraph / 卡片先修或后续**缺边**时，追加 `[ref:...]` 候选先修/后续；
- 所有补充块都声明「未审核，仅作参考；与知识卡/教材冲突时以知识卡/教材为准」；
- 不写入 `knowledge/kgraph/edges.json`，不改知识地图接口与业务语义。

## 运行时

- 服务：`deeptutor/services/curriculum_taxonomy/`（store / match / context）
- 路径解析与 `knowledge/cards` 一致；`LINKEY_TAXONOMY_PATH` 可覆盖文件/目录。
- 打包：`scripts/make_portable.py` 与 `src-tauri/src/sidecar.rs` 已把 `taxonomy` 纳入知识库播种清单。

## 参考对照分析（研究/教研，不进入运行时）

`scripts/taxonomy_reference.py` 用上游 release 数据做覆盖对照、高置信对齐、候选先修边和卡片验收参考；
输出在 `knowledge/review/taxonomy-reference/`（不随安装包分发）：

- `report.md` / `summary.json`：学科 / 学段覆盖、缺科地图、候选边统计；
- `crosswalk.json`：上游 id → 本仓知识点 id（高置信 1:1，保守规则）；
- `candidate_edges.jsonl`：待审先修边（`source_method=taxonomy_reference`），不修改 `knowledge/kgraph/edges.json`；
- `card_rubric.jsonl`：命中卡片的上游 `description / mastery_criteria / diagnostic_question / standards`，供卡片验收；
- `card_audit.jsonl` / `crosswalk_candidates.jsonl`：卡片字面覆盖率预筛（低分优先复核）与第二档待复核对齐候选（不生成候选边）；
- `question_seeds.jsonl`：命中点的上游题参考（含题干/答案/解析/verify，全部标记未审核，仅研究用，不并入题库）。

用法：

```bash
python scripts/taxonomy_reference.py \
  --source path/to/cn-math-taxonomy-data-v2026.12.11.zip \
  --apply-candidates   # 可选：追加到 knowledge/kgraph/candidates/edges.jsonl 审核队列
```
