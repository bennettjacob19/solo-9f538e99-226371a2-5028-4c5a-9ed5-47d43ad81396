# 双路恢复 · 定长虚拟盘租约服务

两路恢复程序共用一张**定长虚拟盘**。任一方进度慢时，值班员可以把尾段字节
移交（handoff）给另一方；所有写入都凭**排他字节范围锁**进行，带请求号重试
只返回原结果。服务用 Flask 编写，`docker compose up` 启动，磁盘镜像、锁表、
移交账本全部落在持久卷里，重启后继续可用。

## 快速开始

```bash
docker compose up --build      # 打开 http://localhost:8000
```

卷 `disk-data` 里保存：

| 文件 | 内容 |
| --- | --- |
| `data/disk.img` | 定长盘面（默认 8192 字节，`DISK_BYTES` 可调） |
| `data/state.db` | SQLite（WAL）：锁、移交账本、暂停写入、各请求的结果缓存 |
| `data/snapshots/` | 验收镜像的暂存目录；下载结束（或断连、重启）即清理，不留半成品 |

页面提供申领锁、写盘、读回、暂停写入、继续、移交尾段、移交记录与按序号
回放锁面，以及**验收与镜像交付**面板。所有动作也可以在命令行用 `curl`
完成，见下文。

## 核心语义

**锁（lease）** = `[lo, hi)` 的排他字节范围 + 客户端名。活动锁之间互不重叠。

**写入**必须整笔落在一把**活动锁**内，且这些字节没有被任何其他活动锁占用，
否则整笔拒绝（`status: rejected`），一个字节也不写。

**移交**把原锁在 `split` 处切开：

* 原锁号不变，缩成 `[lo, split)`，原客户端继续用这个锁号写前段；
* 接手方拿到**新锁号**，覆盖 `[split, hi)`；
* 切分与新锁在**同一个 SQLite 事务**里提交，双方范围同时生效；
* 同一个 `request_id` 重试移交只返回原结果，不会再切一次。

**落盘前暂停（hold）**：写入先登记、把内容存进账本，但不碰盘面；此时其他写入、
移交照常进行。继续时按**当前**锁面重新判定：

* 只要范围碰到已移交的字节 → 整笔退回（`status: returned`），不写任何字节；
* 范围完全落在自己当前锁区内 → 写盘；重复继续只返回原结果。

## 验收轮与镜像交付

值班员在网页点**开始验收**（或 `POST /api/acceptance/start`）后开启一轮验收：

* **盘面保留**，不重新格式化；从这一刻起才开始记账，开始前已在盘上的字节不计。
* 记账点挂在唯一的落盘入口：只有**实际落盘的普通写入**和**暂停续写成功落盘**
  会把对应字节计入，**写全零也算**。暂停登记（held）、被拒绝的写入、同请求号
  重放都到不了落盘入口，天然不计；续写被退回（returned）同样不计。
* 已写字节用有序区间并集维护，自动合并相邻/重叠区间；`GET /api/acceptance`
  返回已写区间与**全部未写字节区间**。
* 验收轮只存在于进程内存：**进程重启后验收轮清空，必须在原盘上重新开始验收**；
  盘面、锁和账本仍从卷里恢复。

取镜像（`GET /api/acceptance/image`，流式 raw 下载）：

* 盘没写齐 → `409`，响应体列出所有未写区间，不产生任何镜像文件；
  没开始验收 → 同样 `409`。
* 写齐后按**分块 + 写代次校验**制作同一时刻的一致盘面：每块只在复制瞬间持锁，
  块之间写盘照常进行；复制期间若有任何写入落盘（代次变化），整轮作废重试。
  连续 8 次都赶上写入 → 返回 `503` 提示重试，**绝不交付拼了不同时刻字节的半成品**。
* 镜像通过流式响应传输，传输期间不持任何锁，写盘无需等复制或下载完成；
  响应结束或客户端断连都会删除暂存文件。响应头 `X-Acceptance-Round` 标明
  对应的验收轮次，`X-Snapshot-Attempts` 标明成功前重试了几次。

## HTTP 接口

客户端名走 `X-Client-Id`（或 body 里的 `client_id`），写操作走 `X-Lease-Id`，
所有变更请求带 `X-Request-Id`（或 body 里的 `request_id`）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/leases` | 申领锁 `{client_id, lo, hi, request_id}` |
| GET | `/api/leases` | 列出全部锁 |
| GET | `/api/leases/<id>` | 单把锁当前区间 |
| DELETE | `/api/leases/<id>` | 释放锁 |
| POST | `/api/leases/<id>/handoff` | 移交尾段 `{to_client, split, request_id}` |
| GET | `/api/handoffs/<request_id>` | 按请求号取移交结果（重启后仍可用） |
| POST | `/api/writes` | 凭锁写盘 `{lo, hi, data_hex \| text, pad_byte, request_id}` |
| POST | `/api/holds` | 同参数，但停在落盘前 |
| GET | `/api/holds` | 列出暂停中的写入 |
| POST | `/api/holds/<request_id>/continue` | 继续（写盘或整笔退回） |
| GET | `/api/leases/<id>/read?lo=&hi=` | 凭锁读回 |
| GET | `/api/disk?lo=&hi=` | 裸读盘面（运维用） |
| GET | `/api/status` | 锁面、尾段、移交记录、暂停列表 |
| GET | `/api/history?seq=` | 按移交序号回放当时的锁面 |
| POST | `/api/acceptance/start` | 开始一轮验收（保留盘面，从零记账；重复调用即重开一轮） |
| GET | `/api/acceptance` | 验收状态：已写/未写区间、是否写齐 |
| GET | `/api/acceptance/image` | 写齐后下载 raw 镜像；未写齐 409 带未写区间，取不到一致盘面 503 |

```bash
# 申领 [0,512)，写入前段
curl -sX POST localhost:8000/api/leases -H 'Content-Type: application/json' \
  -d '{"client_id":"A","lo":0,"hi":512,"request_id":"L1"}'
curl -sX POST localhost:8000/api/writes -H 'Content-Type: application/json' \
  -H 'X-Lease-Id: 1' -d '{"lo":0,"hi":8,"text":"HEADTWO!","request_id":"W1"}'

# 把 [384,512) 交给 B
curl -sX POST localhost:8000/api/leases/1/handoff -H 'Content-Type: application/json' \
  -d '{"to_client":"B","split":384,"request_id":"H1"}'

# B 用新锁号写尾段
curl -sX POST localhost:8000/api/writes -H 'Content-Type: application/json' \
  -H 'X-Lease-Id: 2' -d '{"lo":400,"hi":420,"text":"BTAIL","pad_byte":46,"request_id":"W2"}'

# 同一个移交请求号重试——返回原结果
curl -sX POST localhost:8000/api/leases/1/handoff -H 'Content-Type: application/json' \
  -d '{"to_client":"B","split":384,"request_id":"H1"}'
```

`scripts/demo_handoff.py` 把上面这条链路连同暂停/继续跑一遍：

```bash
docker compose up -d && python3 scripts/demo_handoff.py http://127.0.0.1:8000
```

`scripts/demo_acceptance.py` 演示验收轮：开始前写入不计、全零写入与续写计入、
暂停/拒绝/重放不计、未写齐时 409 列出缺口、写齐后在后台持续写盘的同时下载并
校验 raw 镜像：

```bash
docker compose up -d && python3 scripts/demo_acceptance.py http://127.0.0.1:8000
```

## 一致性

写入盘面与账本在同一事务里：先 `BEGIN IMMEDIATE` 拿写锁，再写盘 + `fsync`，
最后提交。SQLite 用 WAL + `synchronous=FULL`。进程重启后盘面、锁、移交结果
都从卷里恢复，重复请求按 `request_id` 返回缓存的结果。

同一时刻只有一个进程写这份卷——服务是单实例的；多副本需要外部协调锁，
不在本服务承诺范围（见「待补」）。

验收镜像的一致性不靠长事务：镜像分块复制，每块与写盘互斥但只持锁到块末，
全局写代次在复制前后比对，代次不变才交付，否则重试或返回 503。因此镜像
对应本轮内某一时刻已生效的完整盘面，而准备镜像和 HTTP 传输都不会阻塞写盘。

## 测试

```bash
python3 -m pip install -r requirements.txt pytest
python3 -m pytest -q
```

## 待补 / 已知限制

* **单实例**：SQLite 文件锁只保护一个进程里的多线程；跑多副本要换成
  Postgres 或外部租约服务。
* **盘面回放**：`/api/history` 能回放锁面（谁在哪个序号持有哪些字节），
  不提供整盘按时间点回滚。需要的话得加分块快照或操作日志重放。
* **移交不可撤销**：切分提交后没有"收回尾段"接口，只能由接手方再切回去。
* **无鉴权**：`X-Client-Id` 不受校验，只适合可信内网/演练环境。
* **暂停是服务端状态**：暂停期间进程崩溃，重启后仍可继续（账本在盘上），
  但如果客户端丢了自己的 `request_id` 就没有查询入口，需要值班员从
  `/api/status` 的 `held` 列表里找。
* **容量**：盘面固定 `DISK_BYTES`，不支持热扩容；盘面被改大小时服务启动
  会报错，需显式迁移。
* 前端只做操作台，没有登录与操作审计（交接记录在日志里，但没有操作人字段）。
* **验收轮是内存态**：按需求重启即作废，需要值班员重新开始；轮次没有历史归档，
  已下载镜像的轮次号只在响应头和当前进程状态里可查。
* **高写入压力下的镜像**：一致性靠写代次重试（默认 8 次）保证，若写盘持续
  不断、始终抢不到安静窗口，接口返回 503 让客户端稍后重试，而不是放宽一致性。
* 镜像暂存目录与盘面同卷；多副本部署仍受单实例限制约束。
