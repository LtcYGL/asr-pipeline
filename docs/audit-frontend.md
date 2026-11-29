# 前端只读审计 · app/static

- 范围：`app/static/app.js`（3576 行）、`app/static/style.css`（670 行）、`app/static/index.html`（65 行）；已对照 `app/api/routes.py` 的接口与 `merge.label_map` 语义。
- 方式：静态通读 + 后端交叉核对，未运行页面。条目按严重度排序，每条只写问题与一句改法。

## P0 · 会造成注入 / 功能不可用 / 数据不一致

1. `app/static/app.js:1748-1749` · 句子气泡的 `title` 属性直接拼 `s.candidates[].speaker` 与百分比，未过 `esc()`；说话人名含 `"` 即可闭合属性注入（候选来自后端 JSON，属外部数据） · 建议：整串先 `esc(c.speaker + ...)` 再拼接，或改为 `dataset` + 事件里 `el.title =`。
2. `app/static/app.js:96-102`、`1804-1806`、`1753` · 说话人下拉把显示标签写回 `sentence.speaker`，而 `speakerLabel('SPK01')` 会再 `+1` 得到 `SPK02`（标签不幂等），保存后编号跳一位 · 建议：写入前映射回原始 id，渲染时才套 `speakerLabel`。
3. `app/static/app.js:1733-1735`、`1941`、`1966` · `allSpeakers` 一半来自句子原始 speaker、一半来自 `speakerLabel(c.speaker)`，同一人出现两项；选中原始形式时后端 `app/api/routes.py:226-229` 的 `inv` 只认标签，直接 404「说话人不存在」 · 建议：value 统一存原始 id，显示层再转换。
4. `app/static/app.js:530-535`、`2621-2635` · 深链 `#/review/{id}` 下 `currentView.onTick` 只转发给 `dash.onTick`，`drawer.onTick` 从未被调用：抽屉标题、段数、进度、验收区不随 SSE 更新，只有重试/验收/重开才刷新 · 建议：在 `currentView.onTick` 中一并调用 `drawer.onTick(data, list)`（`destroy` 已正确串联，只漏了 onTick）。
5. `app/static/app.js:2753`、`3282-3288`、`3456-3475` · 站点行渲染了 `data-cksite` 按钮，但 `#ckHost` 的委托只匹配 `[data-ckdel]`，`clearSiteCookies()` 全文件无人调用——「清空本站」点了没反应 · 建议：给 ckHost 加 `[data-cksite]` 分支，或删掉该按钮。
6. `app/static/app.js:2536-2542` · `refreshChunks` 对新增 chunk 只 `chunks.push(fc)`，随后 `if (!el) return`，DOM 无插入：任务还在切片时新段落永远不出现，必须重开抽屉 · 建议：`!el` 分支按 idx 顺序 `insertBefore` 渲染该段。
7. `app/static/app.js:1034-1052`、`1061-1070`、`1336-1357` · `renderRows()` 全量重建后对展开行调 `openEntry`，新 entry `chunks=null` 又触发 `loadDetail`；而 tick 中任何未知 id 都会触发 `loadTasks(true)`（≥1.5s 一次），展开的任务因此被周期性重拉详情/重渲染 · 建议：重建时迁移旧 entry 的 `chunks/usage/sig`，有缓存就不 fetch。
8. `app/static/app.js:345-350` · `confirmModal` 对任意 Enter 调用 `done(true)`，且默认聚焦「确认」按钮：误触回车即删除任务、清空 Cookie 或归档验收 · 建议：仅当 `document.activeElement` 为 `[data-yes]` 时回车确认，删除类再加一次确认。
9. `app/static/app.js:1035`、`1350` · `rows.clear()` 丢弃旧 entry 时不 `clearTimeout(entry.timer)`，700ms 防抖的 `refreshDetail` 仍会在已脱离 DOM 的行上发请求 · 建议：清空前 `rows.forEach(e => clearTimeout(e.timer))`。

## P1 · 真实逻辑缺陷 / 状态不一致

10. `app/static/app.js:501-507`、`1154-1160` · 任务列表固定 `?limit=100`，无 offset/翻页，「已归档」统计也只基于这 100 条；超出的旧任务前端不可见，且 SSE 出现未知 id 时就触发全量刷新 · 建议：加 offset 分页或「加载更多」。
11. `app/static/app.js:3396-3397`、`3526-3545` · 导入 Cookie 成功后 `load(true)` 整页重渲染，其它卡片（代理、模型、runtime）未保存的输入全部丢失 · 建议：只重渲染 Cookie 卡，或保存前先收集所有脏值。
12. `app/static/app.js:1573-1594` · `loadPolish` 用裸 `fetch` 绕过 `api()` 的超时/错误封装，失败又把 `polishLoaded` 重置为 false，于是每次 `renderAll` 都重试同一导出接口，且失败无提示 · 建议：改用 `api()`，失败只重试一次并在面板里说明原因。
13. `app/static/app.js:2904-2919` · `delProvider` 直接删除，无 `confirmModal`（`removeTask`、`clearCookies` 都有），点错即丢供应商配置 · 建议：与其他删除一致加确认。
14. `app/static/app.js:2921-2930` · `moveProvider` 只改内存中的 `priority` 不 PUT，而同页 `openProvEditor` 的「确定」立即保存——同一页两套保存语义，用户会以为顺序已生效 · 建议：移动后立即 `PUT /api/providers`，或明确标「未保存」。
15. `app/static/app.js:2499-2512` · `loadReviewChunks` 每次都请求 `chunks?full=1` 与 `sentences?rebuild=1`（后者在后端会重建句子并写回 tasks），重试/验收/合并都会重复一次 · 建议：首次带 `rebuild=1`，之后只 `GET sentences`。
16. `app/static/app.js:281` · `api()` 固定 20s 超时，但供应商测试、Cookie 校验、润色导出可能更久，会先报「请求超时」并中断 · 建议：这些调用显式传更长 `timeout`（`api` 已支持 `o.timeout`）。
17. `app/static/app.js:96-102` · 未匹配编号的名字被截断到 14 字符，两个长名可能截成同一显示名，选人/合并时无法区分 · 建议：截断名保留全名于 `title`，或将截断阈值提高到能区分的长度。
18. `app/static/app.js:1095-1099` · 详情加载失败只写进 `.tdetail`（带「重试」），无 toast；若该行已收起则错误完全不可见 · 建议：失败时 toast 一次，或展开态给出行内提示。
19. `app/static/app.js:2610-2617`、`347-350` · 抽屉的播放快捷键挂在 `document` 上，确认弹窗打开时按空格仍会播放/暂停背后的音频，同时触发按钮 · 建议：`onKey` 里先判断 `#modal` 是否可见。

## P2 · 性能

20. `app/static/app.js:2266-2280`、`2109-2130` · `timeupdate`（约 4 次/秒）每次都整幅重算：1200 点降采样、两遍平滑、新建 `Float64Array`，再重绘波形 · 建议：把归一化包络与底色缓存到离屏 canvas，时间变化只重绘游标/选区层。
21. `app/static/app.js:185-215`、`1884-1890`、`1665-1673` · `diffTokens` 用 `(la+1)×(lb+1)` 的 Int32Array 做 LCS，长段落（数千 token）内存 O(n²)；`rebuildDiffs` 在每次 `renderAll` 和每个改动段落上重跑 · 建议：超阈值（如 2000 token）退化为行级 diff 或跳过，并按段落文本缓存结果。
22. `app/static/app.js:1135-1151` · `patchRow` 每 tick 每行 5 次 `tr.querySelector`，100 行即 500 次查询/tick · 建议：建 entry 时缓存 `{bar,pct,status,chunks,elapsed}` 引用。
23. `app/static/app.js:1042-1045`、`1333-1344` · 每次 tick 都 `updateStats()`（3 次全量 filter + innerHTML），`renderRows` 里还用 `state.tasks.find` 做 O(n²) 匹配 · 建议：统计增量维护，id→task 用 Map。
24. `app/static/app.js:741-745` · 监控浮层每 2s 独立轮询 `/api/system`，同一份数据 SSE tick 也会经 `updateSystemUI`/`paintMonitor` 推送，双通道重复请求 · 建议：浮层只消费 `state.system`，删除轮询。
25. `app/static/app.js:1279-1331` · `mousemove` 委托里做 `closest` + tooltip 定位，鼠标移动时高频执行且未节流 · 建议：rAF 节流，或改用 `mouseover`。
26. `app/static/app.js:471-480` · 全局 1200ms 掉线检测常驻可接受，但阈值 4200 与重连 3000 在 `455/473/477/692` 共出现 4 次 · 建议：提成具名常量。

## P3 · 死代码与样式残留

27. `app/static/app.js:359-389` · `menuModal()` 实现完整（约 30 行）却全文件无调用 · 建议：删除，或接入需要多选项的场景。
28. `app/static/app.js:178` `toneCls`、`1663` `notes`、`2836` `provActiveModels`、`1554` `waveBg`（只声明）均无调用/使用 · 建议：一并删除。
29. `app/static/app.js:2711`、`3538` · `asrKept` 只写不读；`2712`、`3370` · `settingsTouched` 只赋值不读 · 建议：删除，或真的用它做「未保存」提示。
30. `app/static/app.js:3456` · `clearSiteCookies` 未接线（见 P0-5），与 `data-cksite` 一起构成死链 · 建议：接线或整段删除。
31. `app/static/style.css:327、331、316、338` · `.rv-player`、`.rv-timebar`、`.rv-ctl-gap` 在 app.js/index.html 无任何引用 · 建议：删除。
32. `app/static/style.css:456-460` · `.num`、`.w-name`、`.w-url`、`.w-model`、`.key-cell` 无引用；`533` `.stat-inline`、`537` `.back`、`608-609` `.pd-model`、`141` `.btn.busy` 同样无引用 · 建议：删除。
33. `app/static/app.js:933`、`app/static/style.css:631`、`281-288` · 热力图图例渲染了「重试」`sw st-retry`，但后端/前端状态表都没有 retry 态（`CHUNK_STATE` 仅 pending/processing/done/failed，重试会置回 pending），`.sw.st-retry` 是死样式、`.nb.st-retry` 则缺失 · 建议：删掉该图例与样式；若确实要区分重试态，先在后端补 state 并同时补 `.nb.st-retry`。
34. `app/static/style.css:432-434` · `.pick-item` 是 `<a>`，本身无 `border` 声明，`:hover` 却改 `border-color`，悬停没有视觉反馈 · 建议：补基础边框，或改成背景/下划线反馈。

## P4 · 一致性 / 可维护性

35. `app/static/app.js:921-926` 与 `1922-1925` · 导出按钮四行模板重复（只差「润色版/润色」文案） · 建议：抽 `exportBtns(qid)` 复用。
36. `app/static/app.js:62-73`、`81`、`834` · 状态表存在三份（`STATUS`、`STATUS_ORDER`、`TL_LABELS`），新增状态要改三处 · 建议：以 `STATUS` 为唯一来源，顺序表单独维护常量。
37. `app/static/app.js` 魔法数散落：`281`(20s)、`455/477`(3s)、`471/473`(1.2s/4.2s)、`1350/2633`(700/1200ms)、`1529`(700px)、`1557`(40)、说话人上限 8 · 建议：集中为 `TUNING` 常量表。
38. `app/static/index.html:8`、`63` · `?v=29` 需手工同步 CSS/JS 两处，无构建或后端注入，改一处忘另一处就拿到旧缓存 · 建议：由后端模板注入版本号，或改用内容哈希文件名。
39. `app/static/app.js:1-7` · 3576 行单文件单 IIFE，工具、路由、三个视图、设置全混在一起，任何改动都要全局搜索 · 建议（仅在愿意动结构时）：拆 `utils.js`、`api.js`、`views/{dashboard,review,settings}.js`，`state` 收口到单一 store。

## P5 · 现代化建议（确有价值的部分）

40. `app/static/app.js:2408-2420`、`1606-1624` · 粘贴/复制依赖 `document.execCommand`（已废弃） · 建议：粘贴用 `clipboard.readText()` + `beforeinput` 拦截，复制直接用已有 `navigator.clipboard` 分支并删掉 `execCommand` 回退。
41. 视图级状态（`rows`、`expanded`、`chunks`、`sents`）全部藏在各 `view*` 闭包里，SSE 又由 `currentView.onTick` 单点转发（本报告 P0-4 即由此漏线） · 建议：用一个 ~50 行的 `store.subscribe` 替代，视图只订阅自己关心的字段。
42. `app/static/app.js:3274-3297` · 设置页每次重渲染后都要在 `bind()` 里逐项重绑，删除/新增控件容易漏（P0-5 就是漏绑） · 建议：改为在 `#view` 根节点一次性事件委托，按 `data-*` 分派。
43. `app/static/app.js:1511-1534` · 同一个 `.rv-wrap` 上挂了两个 click 监听（一个处理重试/关闭，一个只处理 `#rvMoreBtn`），后续新增行为容易漏在某一侧 · 建议：合并为一个委托处理函数。

> 结论：前端整体结构清楚、转义覆盖较好，但 P0-4（抽屉不实时）、P0-5（清空本站断链）、P0-6（新 chunk 不渲染）三处是会被日常使用直接撞到的功能缺陷；P0-1/P0-2 属于可触发的不一致与注入面，建议最先修。
