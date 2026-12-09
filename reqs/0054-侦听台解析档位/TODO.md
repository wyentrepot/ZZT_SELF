# TODO — 0054 侦听台解析档位

## 已完成
- [x] 解析后端运行期重探测（TTL 45s / none 档 10s）
- [x] 解析失败置脏，下一次调用重新判定
- [x] 状态原因码 + 恢复方法（/api/version、logs/status、logs/open、frames、parse 503）
- [x] `POST /api/logs/reparse` 补当前索引（只补空、幂等）
- [x] CLI：index/frames 打档位，新增 reparse
- [x] 三条判据实测（见 DONE.md）

## 待办
- [ ] CLI 改动需要在技能仓 `/home/02-skill-fc/skills` 单独提交（本工作区授权只覆盖 ZZT_SELF）
- [ ] `wb-listenener` 技能文档 §4「解析档位」补一句：none 不再需要重启进程，可用 reparse 补解析
- [ ] 可选：历史索引若用户明确要求，再评估「就地补解析历史库」（当前按只读红线拒绝）

## 坑
- `/api/logs/reparse` 必须带 body（Pydantic 模型），空请求体会 422
- 建索引整批只判定一次档位；逐帧判会变成「每帧一次探测」
- listener 全量测试有一批环境性失败（Mono/DLL 产物/FakeLogService 签名），比对时用失败集合而不是条数
