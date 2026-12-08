# 柳桥社区电台联排服务

晚间联排使用合成整数单声道样值。录音席登记轨道和带原号的录音块。编排员按指定轨序和静音段校样、冻结发行。播出员和主持席分别领用公共成品，以本地拍位出声。值班员根据公共实播签存，交班人员可按素材原号核对块内位置与实际使用拍。

## 本地运行

使用 Python 3.11 及其标准库。下面两条命令从仓库根目录运行。控制台导出工程时提供 `check_project.py`。在没有控制台入口的源码副本中也可直接运行完整的 unittest 发现命令。

```text
python3 -B check_project.py
python3 -B -m unittest discover -s tests -t . -v
python3 -B -m tests.demo
```

演示从 `samples/evening.json` 录入素材，在独立临时目录启动四个 HTTP 服务和四本 SQLite 账簿，依次校样、冻结、装载、停编排端、实播、重开编排端、签存并查档。演示打印实际样值及原素材使用位置，并断言公共和耳返结果。

常驻运行时，先在项目内建 `.station` 目录，再分别在四个终端运行以下命令。服务只监听 `127.0.0.1`。库文件由服务初始化，重复启动保留已录数据。归档以只读方式打开其他账簿。样例仅由演示主动录入。

```text
mkdir -p .station
python3 -B -m station program --database .station/program.sqlite --port 8101
python3 -B -m station air --database .station/air.sqlite --port 8102 --program-url http://127.0.0.1:8101
python3 -B -m station monitor --database .station/monitor.sqlite --port 8103 --program-url http://127.0.0.1:8101
python3 -B -m station archive --database .station/archive.sqlite --port 8104 --program-db .station/program.sqlite --air-db .station/air.sqlite --monitor-db .station/monitor.sqlite
```

## JSON 接口

POST 发送 JSON 对象，成功返回 HTTP 200 与 JSON。标识符是 1 至 80 个字母、数字、连字符或下划线，取值区分大小写。`load_id` 是正整数。拍号是从 0 起可用的整数，拍范围与静音范围均含两端。存储支持至 SQLite 有符号整数上限前一拍。JSON 布尔值不能代替拍号或样值。播出样值是合成振幅单位。

| 服务 | 请求 | 字段或结果 |
| --- | --- | --- |
| 编排 | `POST /tracks` | `track`。返回已登记轨。 |
| 编排 | `POST /source-blocks` | `source_id`, `track`, `first_beat`, `samples`。返回 `block` 与 `receipt`。 |
| 编排 | `GET /source-blocks/{source_id}` | 读取固定的原声块。 |
| 编排 | `POST /arrangements` | `arrangement_id`, `revision_id`, `first_beat`, `last_beat`, `tracks`, `mutes`。每个静音段含 `track`, `first_beat`, `last_beat`。 |
| 编排 | `GET /arrangements/{revision_id}` | 读取指定修订。另存稿件时使用新的修订号。 |
| 编排 | `POST /proofs` | `revision_id`。返回有序 `beats` 或缺录清单。 |
| 编排 | `POST /releases` | `request_id`, `revision_id`。返回 `release_id`。 |
| 编排 | `GET /releases/{release_id}` | 读取发行号、修订号、拍范围及冻结成品。 |
| 编排 | `GET /releases/{release_id}/beats/{beat}` | 读取带发行号和拍范围的单拍成品。 |
| 公共 | `POST /air-loads` | `run_id`, `release_id`。返回本地装载的公共节目。 |
| 公共 | `POST /air-plays` | `run_id`, `beat`, `request_id`。返回实播首执。 |
| 公共 | `GET /air-runs/{run_id}` | 查询本地装载。末尾加 `/position` 查下一拍，加 `/receipts` 查有序首执。 |
| 耳返 | `POST /monitor-seats` | `seat_id`。返回已开设的普通席。 |
| 耳返 | `POST /monitor-loads` | `seat_id`, `release_id`, `beat`。返回 `load_id`。 |
| 耳返 | `POST /monitor-plays` | `seat_id`, `load_id`, `request_id`。返回实播首执。 |
| 耳返 | `GET /monitor-seats/{seat_id}/receipts` | 按入账顺序查该席实播。 |
| 耳返 | `GET /monitor-seats/{seat_id}/releases/{release_id}/position` | 查下一拍和本席增益除数。 |
| 归档 | `POST /closeouts` | `run_id`, `request_id`。返回 `report_id`。 |
| 归档 | `GET /reports/{report_id}` | 查已签场册的公共首执、耳返首执和实际素材用途。 |
| 归档 | `GET /reports/{report_id}/origins/{source_id}` | 查 `uses`，同一原声块可有多个使用位置。 |

每拍成品有 `beat`, `sample`, `origins`。出处按编排轨序记录 `source_id`, `track`, `beat`, `offset`，偏移从 0 起。零样值仍有出处。有意静音的分量从样值和出处中同时移除。覆盖齐全后按整数求和，再限幅到 −100 至 100。

公共场和耳返各自从发行首拍开始。耳返的拍位和增益按席及发行独立维护，重复装载保留既有状态。增益除数起始为 1，输入绝对值大于 70 时下一拍除数为 2，其余情况为 1。半增益向零取整，最后再限幅。播齐后 `next_beat` 为 `null`。

收录按素材原号复领。发行、公共实播、耳返实播、收场各有独立请求号空间。已提交请求同号同参复领，改参返回 409。发行号与场册号在各自空间中沿用对应请求号。一个公共场只能装载一份发行并签存一次。越拍、错席、轨拍重叠和未播齐收场返回 409，未知对象返回 404，格式错误返回 400。需要上游数据而编排端不可达时返回 503。HTTP 错误对象包含 `error`，缺样另带 `missing` 坐标。场册只包含签存时已入账且属于同一发行的耳返首执，随着后续实播保持原样。

## 两拍片花试播接口

试播使用一份已有的连续两拍底稿修订。底稿按原静音规则必须齐备。另登记一条已开设且尚无原声的专用轨，它不在底稿轨序中。为这条轨留一个尚未使用的原件号。`candidates` 是非空 JSON 对象，键是候选号，值是按底稿拍序排列的两个整数样值。登记成功后这些资料固定。候选登记不产生原声块。每拍只在底稿有效分量与该候选样值全部相加之后限幅一次。

| 服务 | 请求 | 正文及成功应答 |
| --- | --- | --- |
| 编排 | `POST /trials` | 送 `trial_id`、`run_id`、`revision_id`、`track`、`source_id`、`candidates`。应答含 `trial_id`、`run_id`、`first_beat`、`last_beat`。 |
| 公共 | `POST /trial-air-loads` | 送 `trial_id`、`run_id`，两者须与登记一致。应答含这两个字段。一个公共场只装一份，普通场与试播场不能互换。 |
| 公共 | `POST /trial-permits` | 送 `trial_id`、`beat`、`sample`、`request_id`。为已装试播场按底稿拍序签发。许可含 `permit_id`、`trial_id`、`run_id`、`beat`、`sample`、`request_id`、`origins`。`origins` 为底稿出处。 |
| 公共 | `GET /trial-permits/{request_id}` | 按签发请求号读许可，签发成功后即使尚未装入也可核回。 |
| 公共 | `POST /trial-permit-loads` | 送 `trial_id`、`request_id`，按原签发请求号装入该场的许可，返回该许可。 |
| 编排 | `POST /trial-takes` | 送 `trial_id`、`candidate_id`、`samples`。两个实交值须与所选候选一致。一次收妥预留原件，应答含 `trial_id`、`candidate_id`、`block` 和 `receipt`，后二者沿用普通收录形状。 |

试播许可的请求号在许可入口内唯一。同号同参复领，改参返回 409。已签的拍不能换号重签。整段交件用登记的预留原件号识别首次收录，同参复领取回原结果；原声一旦实收，`GET /source-blocks/{source_id}` 可查到原块。在试点登记后，普通 `POST /source-blocks` 使用预留轨或原件号任一项都返回 409。资格冲突不产生新许可或原件。依赖不可达且结果未明时返回 503，依赖恢复后按原号继续办理或复领。不存在的已查明对象仍按原规则返回 404。

试播沿用 `POST /air-plays`、拍位和首执查询。当前拍无已装许可时返回 409，拍位和首执不变。已有合格装入可在编排台停服时兑现，`/air-plays` 应答和 `/air-runs/{run_id}/receipts` 中的试播首执均含 `request_id`、`run_id`、`trial_id`、`beat`、`sample`、`origins`、`permit_id`。首执只记录第一次实际出声，重开后同号同参可复领。

仍通过 `/closeouts` 收场。试播未播齐、尚未实收或首执、许可和原件配不上同一试点时返回 409；补齐可用原收场请求号再办。试播的 `/reports/{report_id}` 含 `report_id`、`run_id`、`trial_id`、按拍序的 `public_receipts` 和 `received_take`。`received_take` 使用试播交件成功应答，底稿在原 `origins` 查询中仍可查实际使用位置。迟收原件单列，不把它补记成实播出处。已签场册照原样复领。普通场、普通耳返不进入试播许可流程。

### 请求样例

`trial_probe.seed(station)` 用原入口登记 `floor`、`late`、`spare`，将 `floor-raw` 的第 1、2 拍录为 `[130,20]`，保存底稿 `trial-base`，返回以下试播登记正文。

```json
{"trial_id":"clip-trial","run_id":"clip-run","revision_id":"trial-base","track":"late","source_id":"clip-raw","candidates":{"A":[20,-20],"B":[35,-30],"C":[-70,40]}}
```

- 登记并装入试播场，签、装、播首拍 100。普通收录换个原号写 `late` 或用 `clip-raw` 写 `spare` 均应返回 409。交 C 或申请次拍 60 也返回 409。此时 `clip-raw` 未入账，公共账只有首拍首执。
- 仍从首拍 100 的场次继续，先签次拍 0，暂不调用许可装入，并丢掉签发的成功回包。此时交 B 返回 409。按签发原号取得 0 的许可，再装入。编排台停服时，原实播入口仍出 0。即使这次出声的回包也丢了，同库重开后原号仍只领这份首执。两拍播齐但未收件时返回 409；编排恢复后收 A，原收场请求可签册，首执样值为 `[100,0]`，迟收原件样值为 `[20,-20]`。
- 在另一次办理中从相同的首拍 100 开始，先交 B 并丢掉成功回包。次拍 0 返回 409，次拍 −10 可签。用原交件参数取得同一 `clip-raw`，改成 A 返回 409。两拍实播和原件齐备后，场册里实播为 `[100,-10]`，迟收原件为 `[35,-30]`。

`python3 -B trial_probe.py` 运行尚未启用试播的对照，查看普通发行缺录、普通收件及公共实播。`hold_success_reply(service, path, drop=True)` 可将一次指定 POST 的成功回复扣在处理完成之后。它返回两个事件，可等请求办完再释放或丢弃这次回复，便于用正常 HTTP 请求比较两种先后。测试结束会还原原处理器。原运行清单继续调用完整回归和正常联排演示。
