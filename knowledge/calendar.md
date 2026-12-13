# 事件日曆

接下來要追蹤的財報、營收和總經事件，未來事件只寫在這裡。每項都要附來源；日期沒有官方公告的寫「待確認」。事件過去之後移到「已過去」，並連到結果寫在哪裡。

- 時間是台灣時間。法定期限遇假日順延到下一個上班日（[公布日對齊](method-timing-revenue.md)）。
- 主題檔的決策摘要不再各自列「下次追蹤」，改成連到這一頁；以前寫的決策摘要是歷史，不改。
- [週回顧](README.md#週回顧)時核對：未來 1–4 週有沒有要在事件前合併的[事件預測](README.md#什麼時候寫)。
- 預測的檢查日看[預測紀錄](predictions.yaml)，這裡不重複列。

## 接下來

| 日期 | 事件 | 主題 | 來源 | 要驗證什麼 | 事件前後要做的事 |
| --- | --- | --- | --- | --- | --- |
| 2026-12-10 03:00 | FOMC 12/08–09 決議 | [台股大盤](market-tw.md)、[資安 PQC](cybersecurity-pqc.md) | [Fed 行事曆](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm) | 升息與否；資安股的失效條件寫到 FOMC 升息會排擠預算 | `E-20261209-fomc` 已合併，12/10 收盤後判定 |
| 2026-12-10 以前 | 11 月營收公布期限 | [記憶體](memory.md)、[資安 PQC](cybersecurity-pqc.md) | 證券交易法第 36 條（[法定期限](method-timing-revenue.md)） | 記憶體三檔的單月營收月增率有沒有轉負 | 公布後更新記憶體的失效條件表 |
| 2026-12-10 21:30 | 美國 11 月 CPI | [台股大盤](market-tw.md) | [BLS 公布時程](https://www.bls.gov/schedule/news_release/cpi.htm) | 通膨和升息的疑慮（11/16 急跌時媒體提到的原因之一） | 要寫事件預測就在公布前合併 |
| 2026-12-29（待確認） | 華邦電高雄 Module B 動工 | [記憶體](memory.md) | 媒體轉述（記憶體證據紀錄 2026-11-03）；公司公告未查到 | 擴產紀律：動工時間和量產時間 | 動工後查公司公告，補量產時間 |
| 2027-01-01 | CNSA 2.0 新採購門檻生效 | [資安 PQC](cybersecurity-pqc.md) | [NSA 新聞稿](https://www.nsa.gov/Press-Room/Press-Releases-Statements/Press-Release-View/Article/4662430/nsa-advises-immediate-transition-to-post-quantum-cryptography-to-protect-nation/)、EO 14412（資安 PQC 證據紀錄 2026-12-02，轉述） | 門檻有沒有延後或豁免（失效條件第 1 列） | 生效前後查 NSA、白宮公告 |
| 2027-01 初（待確認） | Tesla 第四季交車數 | [Tesla](tesla-spacex.md) | Tesla IR，日期還沒公布 | 合併破局之後的 TSLA | 公布後對照 `P-20261209-tsla-hold-331`、`P-20261209-tsla-back-385` 的理由 |
| 2027-01-11 以前 | 12 月營收公布期限（1/10 是星期日，順延） | [記憶體](memory.md)、[資安 PQC](cybersecurity-pqc.md) | 證券交易法第 36 條 | 同 11 月營收 | 同 11 月營收 |
| 2027-01-13 21:30 | 美國 12 月 CPI | [台股大盤](market-tw.md) | [BLS 公布時程](https://www.bls.gov/schedule/news_release/cpi.htm) | 同 11 月 CPI | 要寫事件預測就在公布前合併 |
| 2027-01 中（待確認） | 台積電 2026 年第四季法說會 | [台股大盤](market-tw.md) | 台積電 IR 還沒公布；前一年是 2026-01-15（[科技新報](https://finance.technews.tw/2026/01/15/key-takeaways-from-tsmcs-earnings-call-focusing-on-market-outlook-and-profitability/)，轉述） | 0050 權重最大的公司給的全年指引 | README 列為要寫事件預測的財報 |
| 2027-01-28 03:00 | FOMC 01/26–27 決議 | [台股大盤](market-tw.md)、[資安 PQC](cybersecurity-pqc.md)、[Tesla](tesla-spacex.md) | [Fed 行事曆](https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm)（2026-11-12 修訂，日期在前一次會議確認） | 利率路徑 | 要寫事件預測就在決議前合併 |
| 2027 年初（待確認） | TrendForce 1Q27 合約價預估 | [記憶體](memory.md) | TrendForce，日期還沒公布 | 合約價有沒有由漲轉平或轉跌（失效條件） | 公布後更新失效條件表 |
| 2027-01 到 02（待確認） | 南亞科、華邦電、群聯第四季法說 | [記憶體](memory.md) | 公開資訊觀測站的法說會公告，還沒查 | 2027 年資本支出、Module B 量產時間、群聯存貨（記憶體待確認） | 法說前寫事件預測（README 列為要寫的財報），法說後做深度更新 |
| 2026-12-04 到 2027-03-31（各家日期待確認） | NET、PANW、FTNT 季度財報 | [資安 PQC](cybersecurity-pqc.md) | 各公司 IR，還沒查 | 管理層有沒有主動提 PQC 需求（`P-20261204-us-pqc-transcripts`） | 每家公布後查逐字稿 |
| 2027-02-05（待確認） | FTNT 2026 年第四季財報 | [資安 PQC](cybersecurity-pqc.md) | Fortinet IR 還沒公布；Yahoo Finance 預估（2026-12-13 查詢） | 營收年增和營運自由現金流率有沒有從高峰回落（資安 PQC 待確認 5） | 公布後對照 `O-20261213-ftnt-expectation` 和推論 5 |
| 2027-02 下旬（待確認） | 輝達 FY2027 第四季財報 | [台股大盤](market-tw.md)、[記憶體](memory.md) | 輝達 IR，還沒公布 | AI 資本支出 | README 列為要寫事件預測的財報 |
| 2027-02-10、03-10 以前（遇假日順延） | 1 月、2 月營收公布期限 | [資安 PQC](cybersecurity-pqc.md)、[記憶體](memory.md) | 證券交易法第 36 條 | 台股資服 1–2 月營收有沒有加速（`P-20261204-tw-pqc-rev-lag`，3/11 判定） | 3/10 之後判定該筆預測 |

## 已過去

| 日期 | 事件 | 結果寫在哪裡 |
| --- | --- | --- |
| 2026-11-18 05:00 | 輝達 FY2027 第三季財報（美東 11/17 收盤後） | `E-20261117-nvda` 的回顧 |
