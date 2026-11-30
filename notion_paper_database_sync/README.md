# Notion Literature Reference Sync

扫描 Notion Lab 页面的正文，把能唯一匹配到 Literature Database 的论文引用补上原生 Page Mention。

## 创建 Notion API token

1. 用工作区 Owner 账号打开 Developer Portal。切换到两个数据库所在的工作区，在 `Developer connections → New connection` 创建内部连接，例如 `Literature Reference Sync`，认证方式选 `API token`。[Developer Portal](https://app.notion.com/developers/connections) · [Notion 官方创建指南](https://developers.notion.com/guides/connections-and-tokens/internal-connections#creating-an-internal-connection)
2. 在 `Configuration` 复制 API token 并启用 `Read content`。开始实际同步时，再启用 `Update content`。同步只需要读取内容和更新现有 Block。[Notion 权限说明](https://developers.notion.com/reference/capabilities#content-capabilities)
3. 在 `Content access → Edit access` 选择 Lab Database 和 Literature Database。也可以打开两个数据库的原始页面，分别从右上角 `••• → Connections → Add connection` 添加同一个连接。条目页继承数据库的访问权限。[Notion 页面授权指南](https://developers.notion.com/guides/connections-and-tokens/internal-connections#granting-page-access)

## 配置与启动

在 `notion_paper_database_sync/` 目录激活现有的 `pdf_process` 环境。脚本和测试都使用 Python 3.11+ 的标准库。

```bash
source /dssg/home/acct-bioxsyy/bioxsyy-xyj/xyj/software/uv_env/pdf_process/.venv/bin/activate
```

首次运行时，从模板创建 `.env`。

```bash
cp -n env.example .env
chmod 600 .env
```

- *_DATABASE_ID 是 databse 所在页面的 id，不是特别重要。_DATA_SOURCE_ID 是 databse 设置 > data source > copy data source id 那里复制的，**这个是最关键的** 
- 在本地 `.env` 的 `NOTION_TOKEN` 填入 API token。


Notion API 固定使用 `2026-03-11`。两项查询使用 Data Source Query，页面正文通过 Block Children 游标分页读取。连接需要先获得各自数据库的访问权限。[API 版本](https://developers.notion.com/reference/versioning) · [查询 Data Source](https://developers.notion.com/reference/query-a-data-source) · [读取子 Block](https://developers.notion.com/reference/get-block-children)

## 预览与复核

默认是 dry-run。可以指定 `--dry-run`，也可以省略它。`--lab` 按 `PI` 属性的完整名称筛选。

```bash
python notion_sync.py

python notion_sync.py --lab "Schahram Akbarian" --dry-run --report reports/akbarian.json

python notion_sync.py --dry-run --report reports/sync_report.csv
```

- sync_report.csv 中的内容如下

| 报告状态 | 处理含义 |
| --- | --- |
| `planned` | 唯一匹配，预览中计划插入 Mention。 |
| `already_linked` | 该处引用已有正确 Mention。 |
| `applied` | 更新已提交，或写入响应中断后重读确认了预期内容。 |
| `review` | 标题模糊匹配提供了候选。 |
| `conflict` | 匹配依据不一致、存在无法消歧的重复、已经有疑似错链，或写前复读发现内容变化。 |
| `unmatched` | 未找到合适的条目。 |
| `skipped` | 内容无法安全回写，或属于同步 Block、独立子页面等范围。 |
| `api_error` / `backup_error` | 读取、写入或本地备份失败，详情见报告。 |

复核 Schahram Akbarian 样例时，在报告里查找以下已知匹配。`planned`、`already_linked` 都可用于核对目标 Page ID，找到的论文总数取决于最新数据。

| DOI | 对应 Literature Page ID |
| --- | --- |
| `10.1126/science.aat4311` | `4235a9a0-d942-811f-9ed0-ebea2abf4b57` |
| `10.1038/s41467-025-67959-z` | `4235a9a0-d942-81c1-a1ca-d2605d8c1124` |
| `10.1038/s41467-026-71281-7` | `4235a9a0-d942-81c6-8c12-e13aa5ff7b0a` |

### 识别与匹配规则

脚本识别 DOI 链接、PMID、PMCID、PII 用于识别等价文章 URL。PII 与 DOI 分开处理。也会用标题进行匹配

确定匹配依次取 DOI、规范化的 URL 和规范化的标题。出现多个候选时可以用其他精确依据和已知出版年份、期刊核对。精确依据互相矛盾时转人工复核。模糊匹配仅给出最多五个标题建议。识别过程使用 Notion 里已有的文献信息。

## 实际同步与备份

启用 `Update content` 并复核 dry-run 报告后，显式传入 `--apply`。建议先用目标 Lab 运行一次。

```bash
python notion_sync.py --lab "Schahram Akbarian" --apply --report reports/applied.json
```



## 测试与定时运行

```bash
python -m unittest discover -s tests -b
```

单元测试使用模拟的 Notion 响应，覆盖规范化与匹配决策、嵌套 Block 同步与幂等性、写前冲突和备份失败。真实环境验证使用上面的单 Lab dry-run。


