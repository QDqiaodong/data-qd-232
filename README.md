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
