# FF14 2.x–7.x 全版本生产配方基准数据集说明

本数据集位于 `dataset/recipes_2x_to_7x.json`，包含 **57** 个互异的真实 FF14 生产配方（**37** 道普通/秘籍配方 + **20** 道高难专家配方，数值参数 **0 重复**），严格按版本时间轴从 **2.0 (ARR, Lv50)** 单调排列至 **7.55 (DT, Lv100)**。所有数值字段均从本地游戏数据与 XIVAPI v2 EXD 直接提取并交叉核验，无任何编造数值。

> **7.55 水道代表项说明**：7.55 损毁的水道 5★ 高难包含 3 个数值参数完全一致的职业条目（裁衣匠 `38251` 损毁的水道部件、锻铁匠 `38247` 损毁的水道金属材料、炼金术士 `38252` 损毁的水道炼金树脂，均满足 `rLvl=776`、耐久 60、进展 11250、品质上限 31520、硬门槛 31500、`ConditionsFlag=1523`、`era_bis_7_3`），其余 56 道配方无数值重复项。数据集以 `dt_7_55_aqueduct_5star` 作为唯一代表条目，并在其 `equivalent_recipes` 与 `notes` 字段保留全部 3 个 `recipe_id` 与职业溯源。

## 数据来源与核验方式

- **EXD 原始表（XIVAPI v2）**：`Recipe`、`RecipeLevelTable`、`WKSMissionUnit`、`Action`、`HWDCrafterSupply`、`CollectablesShopItem`（版本哈希 `a6763f1ad063eb10`，已固化离线校验快照 `dataset/sources_snapshot.json`）。
- **本地游戏数据（只读交叉校验）**：
  - `solvers/raphael-rs/repo/raphael-data/data/`（`recipes.rs`、`rlvls.rs`、`items.rs`、`item_names_{cn,en}.rs`、`stellar_missions.rs`、`meals.rs`、`potions.rs`）
  - `solvers/craftzero/repo/data/raphael_catalog.json`（含全量 13,892 条配方、800 级 `rlvl` 及 `conditions_flag`、`stellar_steady_hand_charges`）
- **版本补丁号（Patch）**：以 GarlandTools (`garlandtools.org/db/doc/item/en/3/<item_id>.json`) 与官方补丁记录双向核对。注：GarlandTools 对 2.0 首发物品标注 `1.0`、对 5.51 辉煌工具因 6.0 收藏品重做标注 `6.0`、对 6.45 并入 `6.4`，数据集中均按真实实装补丁归位并在 `sources.patch_note` 注明原始值。
- **球色概率分布（`condition_probs`）与来源透明披露**：
  - **5.x 天穹街 / 5.51 辉煌工具 / 6.x 高难 / 7.21–7.51 宇宙探索高难**：采用第三方 `r/ffxiv` 社区高难球色实测表（`gid=1704064263`，与 `solvers/craftzero/repo/datagen/src/craftzero/sim/conditions.py` 中 `COMMUNITY_GROUPS` 一致），按 `(durability, difficulty, max_quality, conditions_flag)` 精确匹配。
  - **6.x/7.x 常规 4 球配方（`Lv90–100` / `rLvl>=560`）与 `ConditionsFlag=1523` 高难配方（7.41 `dt_7_41_cosmic_oizys_explus_iii` 与 7.55 `dt_7_55_aqueduct_5star`）**：默认数据集口径采用国服 7.55 校准权重（`CalibratedOrbModel::cn_live_755`）：常规 6.x/7.x 为 `86/12/2%`（`Normal/Good/Excellent`），`flag=1523` 高难为 11 态可观测 `expert_markov` 权重（新鲜抽样权重 `p_Sturdy=0.1074`、`p_Robust=0.0924`，`Robust -> Sturdy` 100% 确定性转移，平稳 `Sturdy + Robust` 占比 26.75%）。需要说明的是，该校准所依据的国服实机原始抓包日志不在本仓库内，且被测求解器之一（`icexiv-craft`）与默认模拟器共享该校准权重；因此评测套件同时提供 `--suite community`（`--orb-model-override community`，将 6.x/7.x 常规球色与 `flag=1523` 权重切换为社区标准权重，仍完整保留 11 态可观测 `Robust -> Sturdy` 规则）与 `--suite waterway200`（水道 200 局 `dataset` vs `community` 高精对照）作为独立敏感性对照实验。
  - **7.51 `ConditionsFlag=1491` 纯强韧宇宙高难（`dt_7_51_cosmic_auxesia_explus_robust`，`rid=37986`）**：bit 10（`Robust` 强韧）置位、bit 5（`Sturdy` 结实）未置位（`p_Sturdy = 0`，`Sturdy` 仅在 `Robust` 后的下一回合确定性出现），采用第三方 `r/ffxiv` 社区表 `gid=1704064263:row4` 权重（`Normal 0.32 / Good 0.12 / Centered 0.15 / Pliant 0.10 / Malleable 0.12 / Primed 0.14 / Robust 0.05`）。
  - **2.x–5.x 常规 4 球配方（`ConditionsFlag=15`）**：采用社区标准分布——Lv1–62 为 `76/20/4%`，Lv63–89 品质保证特性为 `71/25/4%`（均遵循 `Good/Poor -> Normal`、`Excellent -> Poor` 马尔可夫规则）。其中 7.31 法恩娜非高难 `rLvl=751`（`rid=36992`）虽 EXD 写 `995`，但实机日志（N=241）证实按常规 4 球运行，因此同时保留原始 `conditions_flag=995` 与 `effective_conditions_flag=15`。

## 各版本配方数量总览

| 资料片 | 等级上限 | 配方总数 | 专家高难 (`is_expert`) | 高亮区间配方数 | 覆盖版本范围 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| 2.x | Lv50 | 5 | 0 | 0 | 2.0 – 2.4 |
| 3.x | Lv60 | 6 | 0 | 0 | 3.0 – 3.4 |
| 4.x | Lv70 | 5 | 0 | 0 | 4.0 – 4.4 |
| 5.x | Lv80 | 10 | 6 | 6 | 5.0 – 5.51 |
| 6.x | Lv90 | 10 | 4 | 6 | 6.0 – 6.51 |
| 7.x | Lv100 | 21 | 10 | 13 | 7.0 – 7.55 |
| **合计** | **Lv50–100** | **57** | **20** | **25** | **2.0 – 7.55** |

## 高亮高难区间定义

横轴绘图时可直接按 `highlight_zone` 字段对以下 5 个高难/特殊区间做背景高亮（普通/秘籍配方为 `null`）：

| 区间名称 (`highlight_zone`) | 资料片 | 覆盖补丁 | 配方数 | 机制特点 |
| :--- | :---: | :--- | :---: | :--- |
| `5.x 天穹街高难` | 5.x | 5.21, 5.31, 5.41 | 3 | 伊修加德重建（Firmament）Phase 2/3/4 专家高难配方，首次引入高难球色与分档收藏品机制。 |
| `5.51 辉煌工具高难` | 5.x | 5.51 | 3 | 5.51 辉煌工具（Resplendent Tools）A/B/C 三阶段专家高难，引入大进展/长持续与高分段门槛。 |
| `6.x 莫雯/辉煌工具与水城高难` | 6.x | 6.3, 6.35, 6.45, 6.5, 6.51 | 6 | 6.x 莫雯/卓越工具（Splendorous Tools）与无人岛/獭獭喷泉/魔法树（含 5★ 硬品质门槛）高难体系，引入好兆头（GoodOmen）。 |
| `7.x 宇宙探索（Cosmic Exploration）` | 7.x | 7.21, 7.31, 7.41, 7.51 | 12 | 7.21 憧憬湾 / 7.31 法恩娜 / 7.41 俄匊斯 / 7.51 奥克塞西亚四星球宇宙探索配方，覆盖 20–80 耐久、多种高难球色池（含 `flag=1523` 与 `flag=1491` 纯强韧 `p_S=0` 的可观测 `Robust` 强韧球）与宇宙任务技能（奇迹之材 / 宇宙稳手 1–4 次）。 |
| `7.x 损毁的水道高难` | 7.x | 7.55 | 1（裁衣/锻铁/炼金代表） | 7.55 100级5星高难（rLvl=776, ConditionsFlag=1523 含可观测 `Robust` 强韧球、无好兆头），RequiredQuality=31500/31520 满品必成、不满品炸锅；以 `dt_7_55_aqueduct_5star` 代表裁衣/锻铁/炼金 3 个同参数职业配方，另配 200 局高精对照降低单题方差。 |

> **宇宙探索单炉充能口径说明**：本 57 题单炉数据集包含 12 道宇宙探索配方，其中 10 道带有任务限定技能（`36205`/`36227`/`36992`/`37002`/`37006`/`37520`/`37531`/`37984`/`38199`/`38200`）。在单炉基准中，这 10 道题直接采用所属 `WKSMissionUnit` 的完整任务充能作为单炉初始值，评测的是**满充能单炉上限工况**。如需在单炉基准上做充能截断对照（如 `c=0` 或 `c=1`），可在 `bench-runner` 中传入 `--duty-charge-cap <u8>`（不会改动原数据集文件）。如需评测跨炉共享充能、串行依赖链阻断与 240s/300s/420s 限时产出，请使用独立的宇宙任务赛道数据集 `dataset/cosmic_missions_7x.json`（见下文“宇宙任务赛道”一节）。

> 说明：`6.x 莫雯/辉煌工具与水城高难` 中 6.35（`35409`）与 6.45（`35608`）在游戏 EXD 中属于非高难 4 球收藏品（`is_expert=false`），6.3（`35491`）、6.5（`35699`）与 6.51（`35683`、`35691`）为真正专家高难（`is_expert=true`）。评测驱动应严格以 `is_expert`、`effective_conditions_flag`、`required_quality` 判定物理机制，以 `category` / `highlight_zone` 做分组与绘图。

## 玩家属性档位（`era_bis` 与 `current_lv100`）

每个配方均绑定两套透明属性配置：
- **`era_bis`**：同期毕业/开荒合理禁断 + 同期 HQ 食药（共 18 档），检验全等级技能集边界（如 Lv50/60 无「掌握」、Lv50 无「坚信/闲静」、Lv60 无「闲静/坯料制作」）与真实同期难度区分度。
- **`current_lv100`**：当前 7.4/7.55 Lv100 毕业属性（金拇指/顶饰 i750 满禁断 + 椒麻鳗鱼 HQ + 魔匠药液 HQ，非专家默认 `5811 / 5576 / 776`，专家证额外 `+20 / +20 / +15`），作为统一对照，检验仅支持 Lv100 的求解器在全历史配方上的表现。

| Profile ID | 组别 | 时期 | 等级 | 作业精度 | 加工精度 | CP | 掌握 | 裸装三围 | 同期食药 |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- |
| `era_bis_2_0` | `era_bis` | 2.0-2.1 | Lv50 | 355 | 345 | 390 | 否 | 355/345/347 | 五海杂烩汤 (HQ) |
| `era_bis_2_2` | `era_bis` | 2.2-2.3 | Lv50 | 405 | 385 | 395 | 否 | 405/385/352 | 五海杂烩汤 (HQ) |
| `era_bis_2_4` | `era_bis` | 2.4-2.5 | Lv50 | 465 | 425 | 405 | 否 | 465/425/362 | 五海杂烩汤 (HQ) |
| `era_bis_3_0` | `era_bis` | 3.0-3.1 | Lv60 | 740 | 715 | 455 | 否 | 740/684/405 | 炖番茄 (HQ) |
| `era_bis_3_2` | `era_bis` | 3.2-3.3 | Lv60 | 885 | 850 | 468 | 否 | 885/819/418 | 炖番茄 (HQ) |
| `era_bis_3_4` | `era_bis` | 3.4-3.5 | Lv60 | 1020 | 980 | 480 | 否 | 1020/949/430 | 炖番茄 (HQ) |
| `era_bis_4_0` | `era_bis` | 4.0-4.1 | Lv70 | 1360 | 1260 | 522 | 是 | 1360/1200/453 | 抹茶 (HQ) + 魔匠药茶 (HQ) |
| `era_bis_4_2` | `era_bis` | 4.2-4.3 | Lv70 | 1540 | 1410 | 538 | 是 | 1540/1349/469 | 抹茶 (HQ) + 魔匠药茶 (HQ) |
| `era_bis_4_4` | `era_bis` | 4.4-4.5 | Lv70 | 1710 | 1670 | 555 | 是 | 1710/1609/486 | 抹茶 (HQ) + 魔匠药茶 (HQ) |
| `era_bis_5_0` | `era_bis` | 5.0-5.1 | Lv80 | 2240 | 2120 | 600 | 是 | 2240/2056/518 | 血色五海杂烩汤 (HQ) + 魔匠药水 (HQ) |
| `era_bis_5_2` | `era_bis` | 5.2-5.21 | Lv80 | 2540 | 2490 | 625 | 是 | 2540/2426/543 | 血色五海杂烩汤 (HQ) + 魔匠药水 (HQ) |
| `era_bis_5_3` | `era_bis` | 5.31-5.51 | Lv80 | 2780 | 2820 | 650 | 是 | 2780/2750/562 | 辣酱炒全蟹 (HQ) + 魔匠药水 (HQ) |
| `era_bis_6_0` | `era_bis` | 6.0-6.1 | Lv90 | 3300 | 3320 | 665 | 是 | 3300/3244/566 | 高山茶 (HQ) + 魔匠药酒 (HQ) |
| `era_bis_6_2` | `era_bis` | 6.2-6.35 | Lv90 | 3820 | 3760 | 685 | 是 | 3820/3670/578 | 近东虾香饭 (HQ) + 魔匠药酒 (HQ) |
| `era_bis_6_4` | `era_bis` | 6.4-6.51 | Lv90 | 4050 | 4050 | 705 | 是 | 4050/3960/598 | 近东虾香饭 (HQ) + 魔匠药酒 (HQ) |
| `era_bis_7_0` | `era_bis` | 7.0-7.05 | Lv100 | 4782 | 4906 | 748 | 是 | 4782/4809/629 | 犎牛牛排 (HQ) + 魔匠药液 (HQ) |
| `era_bis_7_1` | `era_bis` | 7.1-7.21 | Lv100 | 5425 | 5195 | 747 | 是 | 5425/5098/628 | 犎牛牛排 (HQ) + 魔匠药液 (HQ) |
| `era_bis_7_3` | `era_bis` | 7.3-7.55 | Lv100 | 5811 | 5576 | 776 | 是 | 5811/5461/649 | 椒麻鳗鱼 (HQ) + 魔匠药液 (HQ) |
| `current_lv100` | `current_lv100` | 7.4-7.55 | Lv100 | 5811 | 5576 | 776 | 是 | 5811/5461/649 | 椒麻鳗鱼 (HQ) + 魔匠药液 (HQ) |

## 固定随机种子（SHA-256 域分离）与状态球转移约定

- **PRNG 算法**：`splitmix64`（64 位无符号整数，Rust / C# / Python / TS 实现完全一致）。
- **主种子与局数**：`master_seed = 20260755`，提供 `episode_seeds` 共 **200** 个固定种子；标准主评测统一使用 **普通配方 30 局 / 高难配方 50 局**，7.55 水道专项高精对照使用 **200 局**（SE ≈ 2%）。
- **单配方基础派生公式（`dataset_seed`）**：`SplitMix64::mix(episode_seeds[ep] ^ (recipe_id * 0x9E3779B97F4A7C15 & 0xFFFFFFFFFFFFFFFF))`（与 `runner/src/rng.rs` 中 `EpisodeRng::derive_seed` 一致：`SplitMix64::mix` 直接做混洗，**不**在混洗前额外加 `0x9E3779B97F4A7C15`；若 `recipe_id == 0` 则改用 `fnv1a_64(case_id_utf8)`）。注：`episode_seeds[ep]` 由 `splitmix64_next((master_seed << 32) ^ ep)` 生成。
- **域分离随机流（`sha256_domain_separated_v2`）**：
  - Runner 在本地通过 SHA-256 域分离从 `dataset_seed` 派生两路独立 64 位种子，输入中的配方标识为 UTF-8 字符串 `case_id_utf8`（例如 `"dt_7_55_aqueduct_5star"`，而非整数 `recipe_id`），且两路均混入 `env_salt_le`：
    - 环境侧：`env_ep_seed = u64::from_le_bytes(sha256(b"bench-runner-env-v2:" || env_salt_le || dataset_seed_le || case_id_utf8 || ep_idx_le)[0..8])`，驱动状态球流（`cond_rng`）与技能成败流（`action_rng`），不下发给适配器。
    - 求解器侧：`solver_ep_seed = u64::from_le_bytes(sha256(b"bench-solver-rng-v2:" || env_salt_le || dataset_seed_le || case_id_utf8 || ep_idx_le)[0..8])`，通过 `episode_start.episode_seed` 下发，仅用于求解器内部随机数。
  - **默认 salt 的边界说明**：公开标准跑分默认使用固定公开 salt `0x4943455849565632`（`5279139433698186802`，ASCII `"ICEXIVV2"`），以便不同求解器在同一配对状态球与技能成败序列上可复现对比。该固定 salt 仅提供协议层的随机流隔离（避免求解器无意与环境同流耦合），不对读取源码的恶意适配器构成加密隐藏；盲测请显式传入 `--random-env-salt`（或私有 `--env-salt`）。
- **状态球转移模型（11 种客户端可观测状态球）**：
  - `standard_markov`：常规 4 球转移——`Normal` 按配方权重抽 `{Normal, Good, Excellent}`；`Good -> Normal`（100%）；`Excellent -> Poor`（100%）；`Poor -> Normal`（100%）。当 `player_level >= 63` 在 Lv50–60 配方上时，品质保证特性将 `Good` 概率提升至 25%（`rLvl >= 560` 在 `dataset` 口径为 12%）。
  - `expert_markov`：高难 11 态可观测转移——常规步按 `condition_probs` 抽样；`GoodOmen -> Good`（100%）；`Robust`（bit 10，强韧，本步耐久减半）`-> Sturdy`（100%）；无 `Poor` 状态。
  - `--orb-model-override community`（敏感性对照）：将 6.x/7.x 常规 4 球与 `flag=1523` 配方权重切换为社区标准权重（`flag=1523` 保留 bit 10 与 `Robust -> Sturdy` 100% 规则，权重改为社区分布 `Sturdy=0.08, Robust=0.10` 等），用于检验结论对 `cn_live_755` 校准权重的敏感度。

## 完整 57 配方明细表

| # | Patch | Recipe ID | 职业 | Lv / rLvl / 星级 | 耐久 | 难度 | 品质上限 | 最低/目标品质 | Flag (有效) | 任务技能 | 类别 | 中文名 / English Name |
| :---: | :---: | :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- | :--- | :--- |
| 1 | 2.0 | 1395 | WVR | Lv50 / r50 / 0★ | 80 | 180 | 2000 | 0–2000 | 15 | - | `normal` | 显贵短上衣 / Patrician's Coatee |
| 2 | 2.0 | 1506 | CUL | Lv50 / r55 / 1★ | 80 | 210 | 2200 | 0–2200 | 15 | - | `master` | 五海杂烩汤 / Bouillabaisse |
| 3 | 2.0 | 1436 | WVR | Lv50 / r70 / 2★ | 80 | 250 | 2500 | 0–2500 | 15 | - | `master` | 绢布治愈长袍 / Vanya Robe of Healing |
| 4 | 2.2 | 30266 | WVR | Lv50 / r90 / 3★ | 80 | 420 | 2750 | 0–2750 | 15 | - | `master` | 羊绒治愈长袍 / Cashmere Robe of Healing |
| 5 | 2.4 | 30887 | LTW | Lv50 / r110 / 4★ | 80 | 480 | 2900 | 0–2900 | 15 | - | `master` | 奇蜥外套 / Kirimu Coat |
| 6 | 3.0 | 31165 | WVR | Lv60 / r150 / 0★ | 70 | 580 | 2700 | 0–2700 | 15 | - | `normal` | 奇美纤维强袭罩衣 / Chimerical Felt Tabard of Striking |
| 7 | 3.0 | 31095 | LTW | Lv60 / r160 / 1★ | 70 | 660 | 2800 | 0–2800 | 15 | - | `master` | 萨维奈短外套 / Thavnairian Bolero |
| 8 | 3.05 | 30977 | CRP | Lv60 / r180 / 2★ | 70 | 740 | 2900 | 0–2900 | 15 | - | `master` | 星桦木纺车 / Astral Birch Spinning Wheel |
| 9 | 3.2 | 31347 | GSM | Lv60 / r210 / 3★ | 70 | 880 | 3300 | 0–3300 | 15 | - | `master` | 荒神钢御敌耳坠 / Eikon Iron Earring of Fending |
| 10 | 3.3 | 31866 | LTW | Lv60 / r220 / 3★ | 70 | 900 | 3390 | 0–3390 | 15 | - | `master` | 加隆德大地坎肩 / Ironworks Vest of Gathering |
| 11 | 3.4 | 31987 | WVR | Lv60 / r250 / 4★ | 70 | 1000 | 3800 | 0–3800 | 15 | - | `master` | 星绒强袭罩衣 / Star Velvet Tabard of Striking |
| 12 | 4.0 | 3498 | WVR | Lv70 / r290 / 0★ | 80 | 1080 | 3600 | 0–3600 | 15 | - | `normal` | 玉绸背带衬衫 / Twinsilk Suspenders |
| 13 | 4.0 | 3558 | CUL | Lv70 / r300 / 1★ | 70 | 1140 | 4200 | 0–4200 | 15 | - | `master` | 柿叶寿司 / Persimmon Leaf Sushi |
| 14 | 4.05 | 32339 | BSM | Lv70 / r320 / 2★ | 70 | 1200 | 4800 | 0–4800 | 15 | - | `master` | 铬铁长剑 / Chromite Sword |
| 15 | 4.2 | 32555 | BSM | Lv70 / r350 / 3★ | 70 | 1350 | 5200 | 0–5200 | 15 | - | `master` | 夜钢长剑 / Nightsteel Sword |
| 16 | 4.4 | 33073 | BSM | Lv70 / r380 / 4★ | 70 | 1500 | 6100 | 0–6100 | 15 | - | `master` | 罗刹剑 / Rakshasa Blade |
| 17 | 5.0 | 4376 | BSM | Lv80 / r430 / 0★ | 80 | 1780 | 4600 | 0–4600 | 15 | - | `normal` | 矮人银手锯 / Dwarven Mythril Saw |
| 18 | 5.05 | 33379 | ARM | Lv80 / r450 / 2★ | 70 | 2050 | 7900 | 0–7900 | 15 | - | `master` | 中庸御敌战铠 / Facet Mail of Fending |
| 19 | 5.2 | 33801 | BSM | Lv80 / r480 / 3★ | 70 | 2800 | 8500 | 0–8500 | 15 | - | `master` | 伊修加德新型长剑 / Neo-Ishgardian Sword |
| 20 | 5.21 | 33753 | CRP | Lv80 / r481 / 3★ | 60 | 3856 | 12323 | 8500–11400 | 115 | - | `expert_ishgard` [高难] | 第二期重建用的特供衣柜 / Grade 2 Artisanal Skybuilders' Wardrobe |
| 21 | 5.31 | 34415 | CRP | Lv80 / r511 / 4★ | 50 | 4672 | 15656 | 11000–14500 | 115 | - | `expert_ishgard` [高难] | 第三期重建用的特供金匠工作台 / Grade 3 Artisanal Skybuilders' Goldsmithing Bench |
| 22 | 5.4 | 34481 | BSM | Lv80 / r510 / 4★ | 70 | 3600 | 9500 | 0–9500 | 15 | - | `master` | 总督长剑 / Exarchic Sword |
| 23 | 5.41 | 34473 | CRP | Lv80 / r513 / 4★ | 55 | 5059 | 15474 | 11000–14000 | 483 | - | `expert_ishgard` [高难] | 第四期重建用的特供冰盒 / Grade 4 Artisanal Skybuilders' Icebox |
| 24 | 5.51 | 34603 | CRP | Lv80 / r514 / 4★ | 55 | 5077 | 14321 | 12000–14200 | 115 | - | `expert_resplendent` [高难] | 辉煌工具的第一次加工部件：刻木 / Resplendent Carpenter's Component A |
| 25 | 5.51 | 34611 | CRP | Lv80 / r515 / 4★ | 55 | 5095 | 14854 | 12300–14800 | 483 | - | `expert_resplendent` [高难] | 辉煌工具的第二次加工部件：刻木 / Resplendent Carpenter's Component B |
| 26 | 5.51 | 34619 | CRP | Lv80 / r516 / 5★ | 60 | 5470 | 16156 | 13300–16100 | 499 | - | `expert_resplendent` [高难] | 辉煌工具的第三次加工部件：刻木 / Resplendent Carpenter's Component C |
| 27 | 6.0 | 5166 | BSM | Lv90 / r560 / 0★ | 80 | 3500 | 7200 | 0–7200 | 15 | - | `normal` | 球粒陨石手锯 / Chondrite Saw |
| 28 | 6.05 | 34800 | BSM | Lv90 / r580 / 2★ | 70 | 3900 | 10920 | 0–10920 | 15 | - | `master` | 古典风格长剑 / Classical Longsword |
| 29 | 6.2 | 35026 | BSM | Lv90 / r610 / 3★ | 70 | 5060 | 12628 | 0–12628 | 15 | - | `master` | 复兴长剑 / Rinascita Sword |
| 30 | 6.3 | 35491 | CRP | Lv90 / r621 / 3★ | 60 | 7920 | 17240 | 17000 (硬门槛) | 499 | - | `expert_splendorous` [高难] | 家用獭獭喷泉部件 / Smaller Water Otter Fountain Lumber |
| 31 | 6.35 | 35409 | CRP | Lv90 / r580 / 2★ | 60 | 3900 | 11154 | 6600–11000 | 15 | - | `expert_splendorous` | 面向收藏家的马林巴琴 / Connoisseur's Marimba |
| 32 | 6.4 | 35499 | BSM | Lv90 / r640 / 4★ | 70 | 6600 | 14040 | 0–14040 | 15 | - | `master` | 继业者长剑 / Diadochos Sword |
| 33 | 6.45 | 35608 | CRP | Lv90 / r625 / 3★ | 60 | 5280 | 13050 | 7800–13000 | 15 | - | `expert_splendorous` | 面向收藏家的书柜 / Connoisseur's Bookshelf |
| 34 | 6.5 | 35699 | CRP | Lv90 / r644 / 5★ | 70 | 9240 | 20066 | 20000 (硬门槛) | 1011 | - | `expert_splendorous` [高难] | 魔法树建造用部件 / Aetherial Arbor Lumber |
| 35 | 6.51 | 35683 | CRP | Lv90 / r642 / 4★ | 60 | 6600 | 15368 | 7500–15000 | 627 | - | `expert_splendorous` [高难] | 面向收藏家的竹制篱笆墙 / Connoisseur's Bamboo Fence |
| 36 | 6.51 | 35691 | CRP | Lv90 / r643 / 4★ | 60 | 7040 | 16308 | 8000–16000 | 995 | - | `expert_splendorous` [高难] | 面向收藏家的添水 / Connoisseur's Shishi-odoshi |
| 37 | 7.0 | 6118 | BSM | Lv100 / r690 / 0★ | 80 | 6600 | 12000 | 0–12000 | 15 | - | `normal` | 卡扎纳尔手锯 / Ra'Kaznar Saw |
| 38 | 7.0 | 35829 | CUL | Lv100 / r690 / 0★ | 80 | 6600 | 12000 | 6600–11400 | 15 | - | `normal` | 收藏用烤牛肉夹饼 / Rarefied Tacos de Carne Asada |
| 39 | 7.05 | 35830 | BSM | Lv100 / r710 / 2★ | 70 | 7500 | 16500 | 0–16500 | 15 | - | `master` | 旧日王国宽刃剑 / Archeo Kingdom Broadsword |
| 40 | 7.1 | 35959 | BSM | Lv100 / r720 / 2★ | 70 | 8050 | 17600 | 0–17600 | 15 | - | `master` | 探求永恒手锯 / Everseeker's Saw |
| 41 | 7.2 | 36088 | BSM | Lv100 / r740 / 3★ | 70 | 9000 | 18700 | 0–18700 | 15 | - | `master` | 仪仗长刀 / Ceremonial Shamshir |
| 42 | 7.21 | 36193 | CRP | Lv100 / r701 / 1★ | 80 | 8500 | 14000 | 7000–14000 | 15 | - | `cosmic_normal` | 顶级特殊纸 / Stellar Paper |
| 43 | 7.21 | 36205 | CRP | Lv100 / r742 / 3★ | 20 | 4700 | 14900 | 14900 (硬门槛) | 995 | 材料奇迹×1 | `cosmic_expert` [高难] | 宇宙探索用的硬化木板 / Hardened Survey Plank |
| 44 | 7.21 | 36227 | CRP | Lv100 / r748 / 3★ | 70 | 11400 | 29800 | 29800 (硬门槛) | 1011 | 材料奇迹×1 | `cosmic_expert` [高难] | 宇宙探索用的生物燃料 / Survey Biofuel |
| 45 | 7.3 | 37430 | BSM | Lv100 / r750 / 3★ | 70 | 10080 | 19000 | 0–19000 | 15 | - | `master` | 金拇指手锯 / Gold Thumb's Saw |
| 46 | 7.31 | 36992 | CRP | Lv100 / r751 / 3★ | 80 | 7200 | 24100 | 12050–24100 | 995→15 | 材料奇迹×2 | `cosmic_normal` | 改善生活用的单人床 / Enriching Loft Bed |
| 47 | 7.31 | 37002 | CRP | Lv100 / r753 / 3★ | 55 | 10200 | 27900 | 13950–27900 | 243 | 材料奇迹×1 | `cosmic_expert` [高难] | 宇宙素材的高纯度树脂 / Purified Planetary Resin |
| 48 | 7.31 | 37006 | CRP | Lv100 / r755 / 3★ | 65 | 12000 | 32300 | 32300 (硬门槛) | 1011 | 材料奇迹×1 | `cosmic_expert` [高难] | 宇宙素材的树脂球 / Planetary Marble Resin |
| 49 | 7.4 | 37834 | BSM | Lv100 / r770 / 4★ | 70 | 10040 | 21200 | 0–21200 | 15 | - | `master` | 宫廷爱人之剑 / Courtly Lover's Sword |
| 50 | 7.41 | 37520 | CRP | Lv100 / r728 / 2★ | 70 | 9700 | 17300 | 8650–17300 | 499 | 宇宙稳手×1 | `cosmic_expert` [高难] | 发掘工作用的防尘面具 / Excavator's Dust-filtering Mask |
| 51 | 7.41 | 37531 | CRP | Lv100 / r759 / 3★ | 70 | 12500 | 33500 | 33500 (硬门槛) | 1523 | 宇宙稳手×1 | `cosmic_expert` [高难] | 俄匊斯生物焦炭 / Oizys Quasicoke |
| 52 | 7.51 | 37984 | CRP | Lv100 / r771 / 4★ | 55 | 7600 | 21100 | 10550–21100 | 15 | 宇宙稳手×2 | `cosmic_normal` | 应对环境用的折叠阳伞 / Flareproof Compact Parasol |
| 53 | 7.51 | 37986 | CRP | Lv100 / r772 / 4★ | 50 | 7700 | 26000 | 13000–26000 | 1491 | - | `cosmic_expert` [高难] | 高纯度生物燃料 / Purified Biofuel |
| 54 | 7.51 | 38199 | CRP | Lv100 / r774 / 4★ | 45 | 6900 | 22100 | 11050–22100 | 995 | 宇宙稳手×4 | `cosmic_expert` [高难] | 植物再生用的营养球 / Regrowth Formula Compounds |
| 55 | 7.51 | 38200 | CRP | Lv100 / r775 / 4★ | 80 | 7400 | 26300 | 13150–26300 | 515 | 材料奇迹×4 | `cosmic_expert` [高难] | 奥克塞西亚生物焦炭 / Auxesian Biocoke |
| 56 | 7.55 | 38243 | WVR | Lv100 / r770 / 4★ | 35 | 5622 | 14204 | 14200 (硬门槛) | 15 | - | `master` | 强化菜刀用的握柄材料 / Ascendant Twine |
| 57 | 7.55 | 38247 (同参数 38251/38252) | BSM/WVR/ALC | Lv100 / r776 / 5★ | 60 | 11250 | 31520 | 31500 (硬门槛) | 1523 | - | `expert_aqueduct` [高难] | 7.55 损毁的水道 5★ 高难组件（裁衣/锻铁/炼金同参数代表） / 7.55 Crumbling Aqueduct 5★ Expert Component (WVR/BSM/ALC) |

## 宇宙任务赛道数据集（`dataset/cosmic_missions_7x.json`）

除 57 题单炉基线外，本仓库提供独立的宇宙探索完整任务（`WKSMissionUnit`）数据集 `dataset/cosmic_missions_7x.json` 及离线核验快照 `dataset/cosmic_sources_snapshot.json`，覆盖 10 个刻木匠（CRP）代表任务（共 14 道内嵌配方）：

- **串行依赖链（4 个）**：`U31`（7.21 憧憬湾，`36205→36206`，奇迹之材×1，`supply=2`，420s）、`U586`（7.31 法恩娜，`37005→37006`，奇迹之材×1，`supply=1` 零容错，450s）、`U1065`（7.41 俄匊斯，`37526→37527`，宇宙稳手×1，`supply=2`，无限时）、`U1067`（7.41 俄匊斯，`37530→37531`，宇宙稳手×1，`supply=1` 零容错，480s）。
- **同配方有限多炉（3 个）**：`U582`（7.31 法恩娜，`36999`，奇迹之材×1，`supply=2`）、`U1060`（7.41 俄匊斯，`37520`，宇宙稳手×1，`supply=2`）、`U1392`（7.51 奥克塞西亚，`37984` 非高难固定 2 炉，宇宙稳手×2，`supply=2`）。
- **限时 3 阶段超难（3 个）**：`U1395`（7.51 奥克塞西亚，`38198`，奇迹之材×2，`supply=999`，300s）、`U1396`（7.51 奥克塞西亚，`38199`，宇宙稳手×4，`supply=999`，240s）、`U1397`（7.51 奥克塞西亚，`38200`，奇迹之材×4，`supply=999`，EXD `MissionTime=420s`）。

该数据集内置三档装备（`current_lv100_175tool` 含 1.75× 宇宙主手、`era_bis` 同期毕业装+食药、`era_bis_bare` 同期无食药裸装 `5425/5098/628` 与 `5811/5461/649`）与两档计时模型（`standard_live` 2.2s/3.2s + 5.0s UI 开销、`ideal_gcd` 2.0s/3.0s + 3.0s UI 开销）。数据集内嵌全部国服 7.55 实锤 EXD 评价类型（`item_eval_kind`、`refin_thresholds`）、银/金星线与 3 阶段超难过段倍率/延时/回充参数（`stages`、`mastery_proficiency_coeff`），由独立纯函数计分模块 `runner/src/mission/scoring.rs`（`official_cn_755_v1`）执行精确计分，同时保留全部无假设原生诊断指标与逐炉原始轨迹（不包含任何猜测性拟合曲线）。

## 校验与复现

```bash
# 离线全字段校验（仅依赖 Python 标准库，交叉核验本地 raphael_catalog.json / raphael-data 与快照）
python3 dataset/validate_dataset.py
python3 dataset/validate_cosmic_missions.py

# 如需重新联网从 XIVAPI v2 + GarlandTools 拉取并重建数据集与快照
python3 dataset/build_dataset.py
python3 dataset/build_cosmic_missions.py
```
