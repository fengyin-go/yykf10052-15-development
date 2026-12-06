# 签名网关

接收签名请求并按证书类型分配签名通道，核验签名结果、记录操作审计和证书轮换。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 证书管理 | `certificate` | 证书 | 证书编号、证书类型、颁发机构 |
| 签名通道 | `channel` | 通道 | 通道编号、通道类型、当前负载 |
| 签名请求 | `request` | 签名请求 | 请求编号、请求摘要、请求时间 |
| 签名结果 | `result` | 签名结果 | 结果编号、签名值、签名时间 |
| 轮换策略 | `rotate` | 轮换 | 轮换编号、旧证书号、新证书号 |
| 审计记录 | `audit` | 审计 | 审计编号、操作时间、操作类型 |
| 证书吊销 | `revoke` | 吊销 | 吊销编号、证书编号、吊销原因 |
| 签名策略 | `policy` | 策略 | 策略名称、算法类型、密钥长度 |
| 频率限制 | `throttle` | 频率 | 限制编号、请求上限、时间窗口 |
| 时间戳服务 | `timestamp` | 时间戳 | 时间戳编号、签章时间、时间戳令牌 |
| 批量签名 | `batch_sign` | 批量签名 | 批次编号、待签数量、完成数量 |
| 证书链 | `chain` | 证书链 | 链编号、根证书号、中间证书 |
| 在线验证 | `ocsp` | 在线验证 | 验证编号、证书编号、验证时间 |
| 加密机状态 | `hsm` | 加密机 | 设备编号、运行状态、密钥槽数 |
| 密钥备份 | `backup` | 密钥备份 | 备份编号、备份日期、备份方式 |
| 租户隔离 | `tenant` | 租户 | 租户编号、租户名称、签章额度 |
| 异常告警 | `alert` | 告警 | 告警编号、告警类型、告警时间 |
| 批量签章 | `batch` | 批量签章 | 批次编号、任务数量、完成条数 |
| 链上存证 | `notarize` | 存证 | 存证编号、交易哈希、存证时间 |
| 额度管理 | `limit` | 额度 | 额度编号、日剩余量、月剩余量 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 在线验证批量续查 + 异常告警续办

在线验证模块在单笔确认之外新增了**多证书批量续查**工作台（前端导航「批量续查」，
路由 `/ocsp-recheck`，视图 `frontend/src/views/RecheckView.vue`）。后端领域逻辑在
`backend/app/services/recheck.py`，接口在 `backend/app/routers/recheck.py`，
场景主数据（V1/V2 14:00 到期、V3 16:00 到期、颁发方、原验证编号）在
`backend/app/scenario.py` 并播种到 `ocsp` / `certificate` 模块。

验收叙事对应的固定场景：

1. 多选 14:00 到期的 **V1、V2** 一次提交批量续查；16:00 到期的 **V3** 被标记为不在本轮，
   后端也会拒绝把 V3 放入 14:00 截点的批次。
2. 批次为每张证书生成续查受理单（`RC-ACPT-V<证书>-<日期>-<序号>`，即后续复用的**原受理号**）。
   脚本化颁发方：V1 立即返回「证书仍有效」并采纳为取证事实；V2 首轮回执中断、证明被截住，
   不产生取证事实，自动在 `alert` 模块生成「在线验证缺回复告警」（`ALER-RC-V2-...`），
   告警待办记录等待回应的证书、V2 原证明以及同批次 V1 证明及其有效期。
3. 值班员受理告警（可查看原证明）→ 向 V1 送达颁发方更正（更正挂接 V1 首轮原受理号，
   记录**生效轮次=2**，不替换原取证事实）→ 按受理单回查颁发方请求并以 **V2 原受理号**
   触发续办；续办成功后 V2 只有一个取证事实（晚到结论与续办回执按「证书+同次请求」幂等归并）。
4. 批次与告警对同一证书的同次请求（请求键=原受理号）凭办结台账**至多办结一次**，
   重复处置幂等；V2 中断不影响已取得的 V1 证明，告警托管重试只作用于 V2。
5. 每条采用的取证结果都标明 `颁发方`、`原验证编号`、`生效时刻`、`有效期至`；
   处置结果同步回告警待办和通用 `alert` 记录（状态 `已确认` / `已办结·续办取证成功`）。

主要接口（均返回 JSON，动作响应附带最新 `snapshot`）：

| 方法与路径 | 作用 |
| --- | --- |
| `GET  /api/recheck/scenario` | 场景全量快照与 12 项不变量校验 `checks/assertions/all_passed` |
| `GET  /api/recheck/targets` | 可多选凭证及本轮范围（V1/V2 纳入、V3 排除） |
| `POST /api/recheck/reset` | 重置场景到初始播种状态 |
| `POST /api/recheck/batches` | 提交批量续查，body `{"cert_keys": ["V1","V2"]}`（也接受 `certs/certificates`、证书编号、验证编号） |
| `POST /api/recheck/alerts/{ref}/accept` | 受理缺回复告警（ref 可为告警编号 / 工作流 id / 通用 alert id） |
| `POST /api/recheck/alerts/{ref}/handle` | 回查颁发方请求并以原受理号续办办结 |
| `POST /api/recheck/corrections/deliver` | 向 V1 送达颁发方更正（body `{"cert_key":"V1"}`） |
| `POST /api/recheck/issuer/late-response` | 模拟颁发方晚到可用结论（验证归并去重） |
| `POST /api/recheck/issuer/recover` | 模拟颁发方回执链路恢复 |
| `POST /api/recheck/run-script` | 一键按完整叙事回放并返回终态快照 |

兼容别名：`POST /api/ocsp/batch-recheck`、`POST/GET /api/ocsp/recheck`、
`GET /api/ocsp/recheck-scenario`、`POST /api/alert/{id}/retry|continue|recheck|accept`；
通用告警动作接口 `POST /api/alert/{id}/actions` 也支持动作名 `回查并续办` / `受理告警`
（`AlertService` 分派到同一工作流）。

场景验收测试：`backend/tests/test_ocsp_batch_scenario.py`（17 个用例，覆盖选证边界、
首轮回执、缺回复告警、受理与更正轮次、原受理号续办、单取证事实、幂等办结、晚到归并、
通用告警动作分派与一键回放）。运行：

```bash
cd backend && .venv/bin/pytest -q
```

