# 知识卡（cards/）

`index.json` 是目录（"书名"），本目录是内容（"书页"）：每个知识点一张 JSON 卡。
卡是**内置库的核心资产**——讲解口径、提示阶梯、错题归因、动画选型、预生成微课全部从这里取数。

**红线：所有文字均为自写讲义，不粘贴教材/课标原文**；例题自编，不使用教材原题。

## 文件组织

```
cards/
  math/math-009.json
  physics/physics-038.json
  chemistry/chemistry-014.json
  biology/biology-016.json
  .build-state.json        ← 生成器断点续跑状态（勿手改）
```

文件名 = `index.json` 里的 `id`，一一对应，不引入第二套编号。

## schema v1 字段

| 字段 | 类型 | 约束 | 谁消费 |
|---|---|---|---|
| `schema_version` | int | 固定 `1` | 兼容性判断 |
| `id` / `subject` / `grade` / `chapter` | str | 必须与 index.json 对应条目一致 | 全部功能 |
| `title` | str | 以索引标题开头，可追加副标题（"索引标题：副标题"） | 课件页标题 |
| `definition` | str | ≤120 字，一句话讲透 | 讲题"标准口径"第一句 |
| `key_points` | str[] | 2~5 条，每条 ≤60 字 | 讲解要点核对 |
| `prerequisites` | str[] | 必须是 index.json 中存在的 id，不含自身 | 断点诊断、"先补哪个" |
| `teaching_steps` | obj[] | 3~8 步；`{step, detail, visual?}`，`detail`≤160 字 | 提示阶梯、讲解顺序、动画分镜 |
| `common_mistakes` | obj[] | ≥1 条；`{wrong, why, fix}` | 错题归因、判错复盘 |
| `hints_ladder` | str[] | **固定 3 条**：方向 → 方法 → 关键步；不直接给答案 | 提示阶梯（学生说"不会"时逐条放） |
| `example_problems` | obj[] | 1~3 题；`{question, answer, steps[], check, variants?[]}` | 练一练、变式题；理科数值必须自洽 |
| `visual_needs` | str[] | ⊆ index.json 的词表；**必须包含 index 条目里已有的全部值** | 动画/微课选渲染器 |
| `source` | str | 自写依据标注（课标条目/教材目录），不收原文 | 合规溯源 |
| `review` | str | `seed` → `reviewed` →（必要时）`deprecated` | 教研复核流转 |
| `meta` | obj | `{generated_by, generated_at, generator_version}` | 生成器状态 |

## 长度预算（整卡）

- 全卡 JSON ≤ 8KB（超了说明写细了，砍 detail 不砍结构）；
- 3000 张卡全量 ≈ 12~24MB，打包无压力。

## 写作规则（教研复核按此审）

1. **口径统一**：符号、术语全卡一致；`teaching_steps` 必须能独立支撑讲题，学生只读卡也能学会；
2. **提示阶梯不给答案**：第 3 条提示可以点出关键变形，但不出现最终答案；
3. **理科数值自洽**：`answer` 必须能由 `steps` 推出；g 取 10N/kg 时在卡内注明；
4. ** mistakes 写"错法"不写"正确做法"**：`wrong` 是学生真实会怎么错；
5. **不抄原文**：definition/steps 全部改写；`source` 只标注依据出处；
6. **prerequisites 宁缺毋滥**：只填"不会这个就学不懂本卡"的直接前置。

## 生成与校验

```bash
# 校验已有卡（本地即可跑，不需要模型）
.venv/Scripts/python.exe -I scripts/build_knowledge_cards.py --validate

# 预览提示词（不调用模型）
.venv/Scripts/python.exe -I scripts/build_knowledge_cards.py --ids math-009 --dry-run

# 批量生成（需要 .venv + 已配置的 LLM；数据目录用开发目录）
DEEPTUTOR_HOME=data-home .venv/Scripts/python.exe -I scripts/build_knowledge_cards.py --subject math --limit 20
```

- 断点续跑：`.build-state.json` 记录每张卡的"索引条目 hash + 模型"，没变就跳过；`--force` 重生成；
- 前置候选按教材顺序只给"当前知识点之前"的 id（最多 80 个），索引顺序即学习顺序；
- `--verify`：对理科卡的例题调 `k12_tutor.cross_check` 多模型交叉核对（可选，需模型配置）；
- 复核通过后把卡内 `review` 改为 `reviewed`（人工动作，脚本不动它）。
