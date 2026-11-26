# 固定块写回缓存

存储调用方用 `BlockFile(path, page_size=N)` 打开已建的本地块文件，
以从零开始的页号访问恰好 N 字节。 `Buffer(blocks, capacity=M)` 保留最近
使用的 M 页；写入立即对缓存读者可见，普通模式下脏页在淘汰或 `flush()` 时
直接写回。淘汰写失败不会丢弃缓存页；`flush()` 全部写回后同步文件，包括之前
淘汰的页。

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
普通 `Buffer(backing, capacity=...)` 仍保持原有直接写回行为，不承诺多页原子性
或崩溃恢复。下文的 `Buffer.open_recoverable(...)` 另行提供可恢复批次。

## 可恢复批次刷盘

需要把数据页和指向它的索引页作为同一批提交时，使用：

```python
with Buffer.open_recoverable(
    "image", page_size=4096, capacity=64
) as buf:
    buf.write(data_page, data)
    buf.write(index_page, index)
    # 容量不足时，脏页可能已被 LRU 淘汰；读回仍是本批最新完整页。
    buf.flush()  # 成功返回时，整批新页已写入并 fsync 数据文件。
# 退出 with 不会自动 flush；未提交批次在下次 recoverable 打开时撤销。
```

`open_recoverable` 是类方法并返回同一个 `Buffer` 读写接口；返回对象本身也是
上下文管理器。它只打开已存在、大小固定的块文件，在返回前完成必要恢复。支持
0–262144 页、页长 1–4096、容量 1–1024。旧的 `BlockFile(path, page_size=...)`
和 `Buffer(backing, capacity=...)` 参数范围与行为不变。

### 存储文件和提交协议

若数据文件路径是 `image`，恢复信息放在同目录的普通文件 `image.recover`
（即直接在路径字符串后追加 `.recover`）。恢复文件包含两份带校验和/世代号的
超级块，以及每个本批涉及页面对应的一个可复用定长槽：槽头记录页号和 CRC，
槽后是完整页镜像。

- 前台脏页被 LRU 淘汰时，新页写入该页对应的恢复槽，而不是先写数据文件；
  因此淘汰仍然不是提交。
- 同一页在同一批中反复改写、反复淘汰时，始终覆盖同一个槽，恢复文件不随
  覆盖次数增长。额外空间和索引只随该批不同页数 `D` 增长，打开/恢复只读取
  超级块和这 `D` 个槽，不扫描整个数据文件，也不建立全盘页表。
- `flush()` 先把仍在缓存中的脏页写入恢复槽，fsync 恢复文件，再发布稳定的
  `COMMITTED` 超级块。此标记之前崩溃，数据文件尚未被本协议改写，重开丢弃
  恢复槽，得到整批旧值；此标记之后恢复方向固定为 redo 新值，恢复过程中再次
  被杀也只会重复幂等的整页重写，不会改变方向。
- 所有槽中的新页写入数据文件并 fsync 后，才发布空超级块并让 `flush()` 成功
  返回。随后的下一批从槽 0 开始复用此前分配的空间。成功提交或恢复完成后的
  旧逻辑页不会继续占用下一批索引。

这不是整镜像复制：缓存容量、在线导出保留的旧页版本和调用方自己的缓冲区之外，
提交/恢复每次只处理常数个页长缓冲。

### I/O 故障后的状态

恢复模式中，前台写回、提交路径或恢复槽的 I/O 失败会把已经交给调用方的
`Buffer` 置为不可继续使用的状态。之后的 `read()`、`write()`、`flush()`、
`begin_export()` 和已有导出句柄的 `next()` 都会抛出
`cache.RecoverableBufferError`（它同时是 `RuntimeError`、`ValueError` 和
`OSError`）；应调用 `buf.close()`，再重新 `Buffer.open_recoverable(...)`
完成恢复。`close()` 幂等且不会隐式提交。

以下操作没有发生状态修改，仍按原语义重试，不会触发“必须重开”：

- 不涉及写回的普通 `read()` 失败；
- 在线导出句柄取页时的底层读取失败；
- `ExportPressureError` 额度拒绝，包括被拒绝的整次 `flush()`。

### 与在线导出一起使用

恢复模式支持原来的 `begin_export(extra_pages=N)`。其起点 `flush()` 会真正
提交当时的待写批次并同步，然后导出该提交点的顺序镜像。导出期间的额度规则
不变：未消费页第一次脏淘汰或刷盘写回时仍占用一个额外旧页版本槽；即使新页
实际写到了 `path.recover`，也不能绕过 `extra_pages`。推进导出游标并消费对应
页后，保护槽按原规则释放。导出句柄只保障当前存活进程中的旧镜像，不会在重开
后恢复。

### 故障范围

该模式要求 POSIX 本地文件系统、单进程独占访问和固定大小文件；不识别路径别名、
并发写入或外部修改。测试覆盖进程被 `os._exit()` 立即杀死、确定性半页
`pwrite` 注入、恢复 redo 途中再次中断，以及确定性 `fsync` 失败。这里不模拟
整机断电后的磁盘损坏或文件系统校验和失效。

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

可复现的标准库测试包括原有 LRU/重开场景、导出游标释放额度、整次刷盘额度
预检、部分写失败后的双版本保留和重试，以及 `test_recoverable.py` 中的子进程
崩溃/故障注入验收。测试运行时会简短打印额度拒绝与放行分支，以及重开后的实读
页值：

```sh
python3 -m unittest -v
```
