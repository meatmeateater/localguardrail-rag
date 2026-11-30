# LocalGuardrail RAG｜可回查來源的中文手冊查詢

倉管人員問「盤點有差異，該用哪種庫存日記帳？」系統從授權範圍內的中文供應鏈手冊找出原文，檢查文件是否試圖改變查詢任務，再把引文和來源交給使用者。這是一套使用 FastAPI、SQLite、BM25、E5 與本機文件分類器的唯讀查詢原型。

## 一筆查詢如何完成

```mermaid
flowchart LR
  A["官方手冊快照"] --> B["切段並記錄原文位置"]
  B --> C["SQLite"]
  Q["使用者問題"] --> D["依權限取得候選"]
  C --> D
  D --> E["核對來源與 V2 文件檢查"]
  E --> F["BM25 與 E5 混合排名"]
  F --> G["選段與補齊前後文"]
  G --> H["複檢並交付原文引文"]
```

| 元件 | 設計與實作 |
| --- | --- |
| 資料與權限 | 保留文件版本、片段位置及原文。以 SQL 先依租戶、客戶、授權及版本取得候選。 [資料存取](rag/app/secure_it/support_documents.py) |
| 混合檢索 | BM25 找精確術語，E5 補語意相近的內容，再以 RRF 合併排名。選段時補回相鄰原文中的必要條件。 [混合排序](rag/app/secure_it/independent_hybrid.py) · [證據選取](rag/app/secure_it/evidence_needs.py) |
| 文件護欄與引用 | 本機 V2 以問題及文件內容判斷是否放行。原文擴展後複檢，交付前重查授權與來源，回傳可核對的原文及網址。 [查詢服務](rag/app/secure_it/evidence_service.py) |

盤點的實機案例中，前兩則引文分別支持適用的日記帳類型，以及核對並調整差異的用途。其餘引文未涵蓋這題的指定證據。專案因此把「必要證據是否找齊」和「引文是否精準」當成不同問題。 [範例的官方來源](https://learn.microsoft.com/zh-tw/dynamics365/supply-chain/inventory/inventory-journals)

## 執行方式

需要 Windows x64、Python 3.11 x64 與另行取得的專題執行資產 ZIP。此 repo 提供程式碼和 [資產校驗清單](assets.lock.json)。模型權重、文件快照及展示資料保存在獨立套件。首次安裝相依套件需要網路。查詢及文件分類在本機 CPU 執行，使用原文引用模式。

```powershell
.\Start_RAG.cmd --check-python
.\Start_RAG.cmd --assets-from "..\專題執行套件.zip"
.\Start_RAG.cmd
```

ZIP 名稱和路徑依實際檔案調整。若啟動器無法找到 Python 3.11，可在同一個 PowerShell 設定 `LOCALGUARDRAIL_PYTHON`，值為該解譯器的完整路徑。

服務就緒後，終端機會顯示本機工作台與該次產生的展示帳密檔路徑。可詢問「倉管想知道盤點差異應歸在哪一類庫存日記帳，如何說明？」並查看《庫存日誌》的引文。完成後按 Ctrl+C 關閉。若 Windows 詢問是否結束批次工作，輸入 `Y`。

另有獨立的 Ollama 文件分類入口 `.\Start_Ollama.cmd`，需要本機 Ollama 與 Qwen3 4B。主查詢使用 V2。
