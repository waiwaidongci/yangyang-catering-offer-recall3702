# 同车拼团餐规则

供应商在某个配送日、某个区县只跑一趟车，车费是固定总额。多个询价单想搭这趟车，
服务在一次推荐里挑出**能上车的最多单数**。金额一律以分计，日期按业务当地公历日处理。

## 对象

| 对象 | 关键字段 | 说明 |
| --- | --- | --- |
| 拼车菜单 `pool_live_menus` | menu_id、revision、supplier、districts、diets、price_cents、start/end、active | 带版本的菜单；每人份价格固定，整单只订一个菜单 |
| 菜单日余量 `pool_menu_stock` | menu_id、served_on、revision、total | 同一配送日的人份池，**同车各单共用**，锁单后扣份 |
| 车次 `pool_trips` | trip_id、supplier、served_on、district、vehicle_fee_cents、revision | 同供应商+同日+同区县唯一；固定车费 |
| 询价单 `pool_inquiries` | request_id、trip_id、servings、budget_cents、diets、status | open 待拼，locked 已锁单 |
| 锁单 `pool_locks` | request_id、menu_id、meal_cents、vehicle_share_cents、total_cents、quote_fingerprint | 锁单时固化菜单、版本与车费分摊 |

## 动作

1. `publish-carpool-menu` 发布带版本的菜单，`publish-carpool-stock` 发布某日人份余量。
2. `publish-carpool-trip` 建立车次；同供应商、同日、同区县只能有一趟车。
3. `register-carpool-inquiry` 登记待拼询价单（可改写仍 open 的同号单）。
4. `recommend-carpool` 返回能上车的最多单数及每单菜单、餐费、车费分摊和预算校验。
5. `lock-carpool-order` 凭仍有效的 `quote_fingerprint` 锁单并扣共用余量。
6. `read-carpool` 回读同车各锁单的菜单、餐费、运费，以及仍在等待的询价单。

## 推荐算法

- 候选菜单必须同时满足：当前版本 active、覆盖该区县、配送日落在菜单窗口内、
  包含询价单要求的全部餐标（diets），并且当日人份池余量足够。
- 每单整订一个菜单，餐费 = 单价 × 份数；同车各单共用菜单余量。
- 在「餐费 + 车费分摊 ≤ 各单预算」「菜单余量不超卖」的约束下，用回溯搜索求
  **上车单数最大**的方案；存在并列时优先保留单号更小的集合，菜单按单价、菜单号
  升序选取，保证结果确定。
- 未上车的单子给出原因：`no-eligible-menu`（无满足区县/日期/餐标的可履约菜单）、
  `above-budget`（最便宜菜单加车费仍超预算）、`capacity-short`（菜单余量不足）。

## 车费分摊（到分）

固定车费按当前参与分摊的单子平分到分：`base, remainder = divmod(车费, 单数)`，
每单先拿 `base` 分，余下的 `remainder` 分按**单号从小到大各补一分**。

锁单后其菜单与运费照旧。再来询价时，已锁单不再参与分摊，只把
`车费 − 已锁定运费` 的剩余部分平分给仍在等待的单子。因此车次降费不得低于已锁定
运费之和，否则发布被拒绝。

## 并发与幂等

- 每个写动作跑在 `BEGIN IMMEDIATE` 事务里，SQLite 串行化写入，超卖会被余量条件
  语句挡下并回滚。
- 推荐结果带 `quote_fingerprint`，覆盖车次版本/车费、已锁单、待拼单和各菜单余量
  版本。锁单时指纹必须仍与当前推荐一致，否则要求重新询价；菜单或余量在期间变化
  都会使旧报价失效。
- 同一 request_id 重放锁单直接返回已存结果，不重复扣份；HTTP `Idempotency-Key`
  重放相同请求只生效一次，改换参数返回 409。只读与推荐动作不缓存，始终重读状态。
