# 固定块写回缓存

存储调用方用 `BlockFile(path, page_size=N)` 打开已建的本地块文件，
以从零开始的页号访问恰好 N 字节。 `Buffer(blocks, capacity=M)` 保留最近
使用的 M 页；写入立即对缓存读者可见，脏页在淘汰或 `flush()` 时写回。
淘汰写失败不会丢弃缓存页；`flush()` 全部写回后同步文件，包括之前淘汰的页。

自制的三页文件演示了 LRU 和脏页刷盘后的真实字节：

Python 3.9+，仅标准库。从仓库根目录运行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install --no-index -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -m unittest -v
.venv/bin/python demo.py
```

依次输出 `cached: aaaabbbbcccc`、`evicted: aaaaBBBBcccc`、
`reopened: AAAABBBBcccc`。运行环境需提供 POSIX `pread/pwrite`。
独占单进程使用，不允许同时有其他句柄写入或调整文件大小。
关闭底层文件不会隐式刷新缓存；调用方必须显式 `flush()`。
不承诺多页原子性、崩溃恢复或并发访问；一次失败可能已写入部分字节。

## 在线导出固定点镜像

`Buffer.begin_export(*, extra_pages)` 会先执行与 `flush()` 相同的脏页写回和
底层同步；成功后返回顺序迭代句柄，用 `next()` 或 `for` 按页号取得
`(page, data)`。导出的是开始时那个已同步固定点，不会预先扫描或复制整个文件：

```python
export = buf.begin_export(extra_pages=4)
try:
    for page, data in export:
        ...  # 按 page 递增消费；产出后该页立即解除导出保护
finally:
    export.close()  # 幂等；读完或放弃剩余页后都可调用
```

导出期间，前台仍调用同一个 `Buffer.read()`、`write()` 和 `flush()`。
当某个尚未被导出消费的页第一次要写回原文件时，Buffer 会先把固定点旧页保存在
一个额外页版本中。`extra_pages` 限制可同时保留的这种旧页数量（0–128）。

如果额外额度不足，需要淘汰的 `read()`/`write()` 或整次 `flush()` 会抛出
`cache.ExportPressureError`（它是 `RuntimeError` 的子类）。拒绝淘汰时不会改动
缓存、脏状态和 LRU 顺序，也不会写数据文件；`flush()` 会在任何写入或同步前
检查整次刷盘所需额度。调用方可以顺序消费导出页以释放对应额度，也可以调用
`export.close()` 放弃导出并释放全部额外额度，然后原样重试刚才的前台操作：

```python
try:
    buf.read(7)
except cache.ExportPressureError:
    export.close()       # 释放所有导出旧页额度，不做 I/O
    buf.read(7)          # 缓存状态未被拒绝操作改变，可以重试
```

在线导出的参数边界为：文件最多 262144 页、页长 1–4096 字节、Buffer 容量最多
1024 页、`extra_pages` 为不含布尔值的 0–128 整数。越界会在开始刷盘前抛出
`ValueError`；不使用导出时，原有 Buffer 几何和容量行为不变。

可复现的标准库测试包括原有 LRU/重开场景，以及导出游标释放额度、整次刷盘额度
预检、部分写失败后的双版本保留和重试：

```sh
python3 -m unittest -v
```
