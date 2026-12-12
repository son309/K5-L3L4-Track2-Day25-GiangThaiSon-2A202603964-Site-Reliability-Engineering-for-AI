# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Giang Thái Sơn · MSSV: 2A202603964 (theo tên repo). Ngày đo: 12/12/2026, UTC+7.
Máy: AMD Ryzen 5 6600HS Creator Edition, 6 lõi vật lý/12 luồng (WinAPI), Windows 11 build 26300, Python 3.13.2 AMD64. Chạy local, mock provider, không dùng API trả phí hay Docker.

## Phần A: SLI, SLO và baseline

**A1.** Availability SLI = request HTTP 200 / tổng request; mục tiêu 99% trong 30 ngày. Latency SLI = tỷ lệ request thành công có TTFT ≤800 ms; mục tiêu ít nhất 95%. SLI là số đo, SLO là mục tiêu, SLA là cam kết với khách hàng kèm hậu quả khi vi phạm. Lab không mô phỏng bồi thường SLA.
TTFT tính từ lúc gateway nhận request đến token đầu, gồm hàng đợi, retry và backoff. TPOT là thời gian trung bình giữa các token tiếp theo: TTFT phản ánh chờ ban đầu, TPOT phản ánh tốc độ đọc câu trả lời. Tổng latency còn phụ thuộc số output token nên không thay thế hai SLI này.
`good_rate` của harness = request 200 **và** TTFT ≤800 / mọi request, gồm cả 429/503 trong mẫu số. p95 TTFT chỉ tính trên request thành công; chỉ nhìn p95 có thể bỏ qua số request bị từ chối.

**A2.** Nguồn: `results/baseline.requests.jsonl` và `results/baseline.json`. Có 137 request, 137 thành công, success tính lại = 1.0000. Sắp TTFT tăng dần, lấy chỉ số `min(n-1, int(0.95*n))` (đánh số từ 0) trên các dòng status=200: p95 tự tính **173.6 ms**, bằng JSON **173.6 ms**. Đây là quy ước percentile của harness; dùng nội suy hoặc nearest-rank có thể ra số khác. TPOT p50/p95 = 8.51/8.77 ms; `meets_slo` = True. Bản starter ở `results/before/baseline.json` có p95 184.0 ms. Log span ở `results/baseline.spans.jsonl` dùng GenAI semconv v0.1.0, trạng thái Development, không có nội dung prompt hay dữ liệu khách thật.

**A3.** 30×24×60 = 43.200 phút. Budget 1% = **432 phút** tương đương mất dịch vụ khi lưu lượng đều. 300 req/phút tạo 12.960.000 request/30 ngày; budget = **129.600 request lỗi**. Khi lưu lượng biến động, request budget và phút downtime không hoán đổi trực tiếp. Các lượt đo ngắn không chứng minh availability 30 ngày.

## Phần B: Resilience dưới chaos

**B1.** Mỗi ô là **success_rate / p95 TTFT (ms) / amplification**. Không có request 200 thì không có p95.

| Thay đổi | errors | outage | ratelimit |
|---|---|---|---|
| Starter | 0.7681 / 169.5 / 1.000 | 0.0000 / không có mẫu / 1.000 | 0.8519 / 189.9 / 1.000 |
| Retry + full jitter | 0.9420 / 195.4 / 1.232 | 0.0000 / không có mẫu / 2.000 | 0.8889 / 1151.2 / 1.173 |
| + circuit breaker | 0.9130 / 182.2 / 1.188 | 0.0000 / không có mẫu / 0.203 | 0.8519 / 1148.1 / 1.062 |
| + fallback | 1.0000 / 170.9 / 1.290 | 1.0000 / 106.7 / 1.203 | 0.8889 / 1139.4 / 1.346 |
| Cuối: bỏ retry 429, admission | 1.0000 / 169.5 / 1.290 | 1.0000 / 90.0 / 1.203 | 0.8519 / 185.7 / 1.074 |

Nguồn theo thứ tự: `results/before/chaos.json`, `results/stages/retry/chaos.json`, `results/stages/breaker/chaos.json`, `results/stages/fallback/chaos.json`, `results/chaos.json`. Các file `.requests.jsonl` và `.spans.jsonl` cùng thư mục là bằng chứng chi tiết; meta lưu SHA-256 policy của từng lượt. Mỗi bước giữ thay đổi bước trước:
- Retry: 2 lần/model, `is_retryable` nhận 429/502/503/504; full jitter U(0, min(0,1; 0,025×2^(attempt−1))) giây. Khi có header, delay = retry-after + jitter, không cắt ngắn cooldown.
- Breaker: 5 lỗi liên tiếp mở mạch, chờ 2 giây, cho đúng một thread probe; probe thành công đóng, lỗi mở lại. Khoá bảo vệ trạng thái; bỏ qua kết quả đến muộn khi open và kết quả thread khác khi half-open.
- Fallback: `main-large` → `fallback-small`; giữ retry 429 để đo đánh đổi, chưa bật limiter/shedding.
- Cuối: bỏ 429 khỏi retry predicate, socket timeout 0,7 giây; token bucket và admission như phần C. Đây là bước tích hợp nhiều thay đổi, không dùng hàng cuối để quy công cho một hook riêng.

Retry đơn thuần làm outage amplification tăng lên 2 mà success vẫn 0. Breaker giảm cuộc gọi vô ích nhưng không tự cứu request khi không có model thay thế. Fallback mới phục hồi availability. Dao động giữa các lượt còn do thứ tự thread và RNG provider, không phải thực nghiệm hoàn toàn xác định theo seed.

**B2.** Chỉ retry 502/503/504: lỗi gateway/provider tạm thời. Không retry 400/401/403/404 vì cần sửa request/quyền truy cập; retry vừa lãng phí quota vừa che lỗi gốc. Không retry toàn bộ 5xx một cách mù quáng. Mock chat chỉ sinh nội dung, không có side effect; production có tool tạo đơn/thanh toán phải dùng idempotency key và kiểm tra kết quả trước retry. Amplification = `provider_calls / requests`; rejection tại gateway không gọi provider nên có thể làm chỉ số này thấp đi. Không đánh giá amplification tách rời success/good_rate.

**B3.** Starter ratelimit: success 0,8519, p95 189,9 ms. Bước retry: success 0,8889 nhưng p95 1.151,2 ms; bước fallback còn retry 429: success 0,8889, p95 1.139,4 ms. Bản cuối: success 0.8519, p95 185.7 ms (`results/chaos.json`). Chấp nhận giảm availability ở quota cạn để bảo vệ thời gian chờ, không tuyên bố kịch bản này đạt SLO 99%. `retry-after` ≥1 s đã vượt toàn bộ ngân sách TTFT; không được rút ngắn header để đẹp số. Hai model dùng cùng bucket input-token theo key, đổi model không tăng quota; frozen gateway vẫn có thể gọi fallback rồi nhận thêm 429. Production cần admission theo token, deadline tổng và quota awareness trước fallback.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Cấu hình cuối: rate 9 req/s/tenant, burst 14 request, max_inflight 10. Bucket bắt đầu đầy, refill bằng đồng hồ monotonic, trần burst; một lock bao cả refill và trừ token. Burst cho phép đợt đến ngắn của tải bình thường; replay lịch Poisson baseline bằng seed của harness cho thấy burst 10/rate 9 loại 4/137 request, burst 14 giữ đủ 137. Đây là phép kiểm tra limiter trước khi chạy tích hợp, không phải số liệu ghi thêm vào `results/`.
Từ provider 6 slot và thời gian phục vụ xấp xỉ 0.385 s (phần D), capacity khoảng 15.59 req/s. Noisy sau refill chỉ còn 9 req/s, chừa khoảng 6.59 req/s cho shop tải 5; burst có thể vẫn gây shed. Ba tenant đồng thời dùng hết quota có thể vượt capacity, vì vậy cần cả giới hạn tổng. Không có bảo đảm công bằng tuyệt đối với một cap chung.

**C2.** Nguồn: `results/before/fairness.json`, `results/fairness.json`.

| Tenant/lượt | success_rate | good_rate | p95 TTFT ms | HTTP counts |
|---|---|---|---|---|
| shop trước | 0.9444 | 0.1111 | 9938.2 | {'200': 34, '504': 2} |
| shop sau | 0.9444 | 0.9444 | 274.2 | {'200': 34, '503': 2} |
| noisy trước | 0.8984 | 0.0525 | 9921.6 | {'200': 274, '429': 28, '504': 3} |
| noisy sau | 0.3148 | 0.3148 | 332.0 | {'200': 96, '503': 7, '429': 202} |

Starter xếp hàng nhiều giây: HTTP 200 vẫn có thể là request chậm, vô ích với người dùng. Trả 503 sớm (`reason=shed`) giải phóng tài nguyên cho request còn khả năng đạt SLO; hết token trả 429 (`tenant_rate_limit`). Hai loại này không được tính là good. Cap 10 cho phép một ít hàng đợi so với 6 slot, đồng thời giới hạn tích tụ. Không dùng p95 cũ làm điều kiện từ chối độc lập vì chỉ request thành công mới cập nhật mẫu, dễ khiến gateway mắc kẹt không mở lại. Frozen gateway tách bước đọc/increment inflight nên cap này xấp xỉ, production phải dùng semaphore/admission nguyên tử.

**C3.** Ba replica với bucket RAM độc lập sẽ cho phép gần 3×quota và burst. Cần quota chung theo tenant, dùng Redis Lua nguyên tử để refill/check/decrement, TTL và chiến lược khi Redis lỗi. Với LLM phải dự trù input + output token, hoàn/điều chỉnh theo usage thật, phân biệt TPM và RPM; request dài chiếm slot lâu hơn. Redis chưa được triển khai trong bài stdlib này.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Nguồn: `results/before/ramp.csv`, `results/ramp.csv` và hai `ramp_meta.json` tương ứng.

| Offered req/s | Goodput trước | Goodput sau | p95 trước ms | p95 sau ms | success sau |
|---|---|---|---|---|---|
| 4 | 3.5 | 3.5 | 167.9 | 154.0 | 1.0 |
| 8 | 6.33 | 6.33 | 227.0 | 205.2 | 1.0 |
| 12 | 11.83 | 11.5 | 392.9 | 325.8 | 0.9718 |
| 16 | 16.5 | 16.0 | 803.6 | 394.7 | 0.9143 |
| 20 | 7.17 | 15.5 | 1555.6 | 401.3 | 0.8017 |
| 24 | 7.33 | 15.33 | 3139.9 | 441.1 | 0.6345 |
| 28 | 3.0 | 16.33 | 5201.1 | 443.2 | 0.5537 |

`first_step_below_slo_rps`: trước **16**, sau **12** req/s. Harness định nghĩa bằng good_rate <0,99, nghiêm hơn riêng mục tiêu 95% TTFT; đây không nhất thiết là điểm hàng đợi bắt đầu tăng. Starter goodput sụp sau bậc 16; bản cuối từ chối có kiểm soát để giữ goodput. Tại 28 req/s, goodput 16.33 / max 16.33 = **100.00%**, so với yêu cầu ≥80%. Shedding không biến toàn bộ 28 req/s thành thành công.
Tải là open-loop Poisson, không đợi request trước xong nên phản ánh hàng đợi; closed-loop có thể giảm tải lúc server chậm và gây coordinated omission. Bậc ngắn 6 giây có dao động: số request thực tế/6 có thể cao hơn offered trung bình.

**D2.** `main-large` có 6 decode slot (`vlab/provider.py`), request ramp có 32 output token. TPOT trung bình baseline đo được 8.542 ms; W ước lượng = TTFT phục vụ danh định 0,120 + 31×TPOT = **0.3848 s**; capacity ≈6/W = **15.59 req/s**. Dùng Little: L≈λW, tại 16 req/s cần 6.16 slot, sát/vượt 6 nên backlog xuất hiện. Mean `total_ms` baseline thực đo là 0.3998 s, còn gồm overhead và đợi; không coi TTFT 120 ms là toàn bộ thời gian giữ slot. `max_goodput_rps` đo 16.33 có thể lệch vì jitter, Poisson, sample ngắn và phần queue cho phép. Fallback có 12 slot riêng nhưng không tự gánh tải ramp nếu main vẫn trả 200; không cộng capacity hai model như thể có load balancer.

**D3.** Ước lượng cho 60 req/s, chưa kiểm thử production: chọn điểm đã đo đạt success≥99%, p95≤800 là **8 req/s**/cặp gateway-provider. Cần ceil(60/8) = **8 provider và 8 gateway**, ghép thành các cặp độc lập để tránh một hàng đợi provider chung; thêm một cặp dự phòng thành **9+9** để chịu mất một cặp. Đây là phương án bảo thủ, không phải số gateway tối thiểu. Mỗi gateway tải 8 có L≈3.08<10; cần cân bằng tải đều và cùng phân phối độ dài token. Nếu chỉ tăng gateway mà giữ một provider thì decode slot vẫn là bottleneck. Cần scale quota tenant theo tải hợp đồng toàn cụm (ví dụ ba tenant chia đều 60 thì mỗi tenant 20 req/s), Redis chia sẻ quota, quota provider đủ lớn, rồi ramp lại và đo failover. Giữ nguyên quota 9 req/s toàn cụm sẽ không phục vụ được ví dụ 60 này.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Giữ availability 0,99, window 30 ngày. Burn = (errors/requests trong cửa sổ)/0,01; rule chỉ bắn khi **cả** long và short có burn **lớn hơn**, không phải bằng ngưỡng. Request-weighted window, không lấy trung bình đơn giản các tỷ lệ phút.

| Rule | Long/short phút | Burn | % budget ở long window nếu tải đều |
|---|---|---|---|
| page-fast | 60 / 5 | 14,4 | 14,4×60/43.200 = 2% |
| page-slow | 360 / 30 | 6 | 6×360/43.200 = 5% |
| ticket-chronic | 4.320 / 360 | 1 | 1×4.320/43.200 = 10% |

Cửa sổ dài lọc spike; cửa sổ ngắn giúp ngừng báo sau phục hồi. Kết quả `results/alerts.json` (None nghĩa là không bắn; budget là phần vượt nền trên tổng request 30 ngày):

| Sự cố | Page trễ phút | Ticket trễ phút | Budget tiêu |
|---|---|---|---|
| fast_burn | 34 | None | 4.66% |
| slow_burn | 273 | None | 2.40% |
| blip | None | None | 0.29% |
| chronic | None | 2200 | 19.13% |

Summary: fast page=True, slow page=True, chronic ticket=True, chronic page=False, blip page=False, noise_pages=0. Tải ngày/đêm làm budget thực khác phép tính thời gian giả định tải đều. Các rule page có thể chồng nhau, cần grouping/dedup khi đưa vào hệ thống alert thật.

**E2. Runbook page-fast.** Người thực hiện: Giang Thái Sơn trong lab; production chuyển cho on-call gateway/provider.
1. Acknowledge page, kiểm tra cả hai burn window, số request và phạm vi tenant; xác nhận bằng `success_rate`, `good_rate`, TTFT p95/p99, `provider_calls`, amplification, `fallback_share`. Kiểm tra lỗi thật trước khi coi đây là nhiễu.
2. Tìm request theo `correlation_id`; phân nhóm `tenant`, `status`, `reason`, `model`, `fallback`, `attempts`, `ttft_ms`, `tpot_ms`, `total_ms`, input/output token. Dùng span GenAI request/response model, usage, HTTP status để phân biệt provider_503/504, quota, shed. `/healthz` chỉ chứng minh process sống; `/readyz` phản ánh khả năng nhận traffic khi draining, không bảo đảm provider khoẻ.
3. Nếu lỗi main tăng: giữ breaker và fallback hoạt động; kiểm tra chất lượng/chi phí fallback, không tăng retry đồng loạt. Nếu do một tenant/quota: siết quota tenant đó, admission theo token và phối hợp tăng quota provider. Nếu do hàng đợi: giảm inflight/tải, ưu tiên traffic thiết yếu, scale provider theo capacity đã đo. Thay đổi CONFIG cần reload/restart gateway có kiểm soát, lab không có API đổi cấu hình nóng.
4. Sau mỗi biện pháp so hai burn window, goodput, p95 và amplification; theo dõi tenant còn lại. Có rollout thì đối chiếu thời điểm và rollback nếu bằng chứng phù hợp. Không ghi prompt/PII vào log.
5. Escalate ngay khi cả main/fallback mất khả dụng, có side effect không rõ trạng thái, hoặc không xác định được nguyên nhân sau 15 phút; liên hệ người phụ trách provider/quota và thông báo ảnh hưởng. Đây là quy trình đề xuất, không phải hành động đã xảy ra trong replay.
6. Đóng khi short và long của page về dưới ngưỡng, success/TTFT phục hồi theo cửa sổ vận hành, hàng đợi ổn định và có theo dõi sau giảm thiểu. Ghi timeline, owner và các việc còn mở; tạo ticket cho chronic thay vì đóng rồi bỏ theo dõi.

**E3. Postmortem fast_burn — replay mô phỏng, không đổ lỗi (≤1 trang).**
- Tóm tắt: nguồn mô phỏng tăng error ratio lên 25% trong 60 phút; rule page-fast phát hiện sau **34 phút**. Không có khách hàng hay sự cố production thật trong thực nghiệm.
- Tác động: mất **4.66% budget request 30 ngày vượt nền** theo `results/alerts.json`; không đổi thành số phút downtime khi tải không đều.
- Timeline được xác nhận: phút **7800** bắt đầu; phút **7834** page; phút **7860** nguồn lỗi trở lại nền theo kịch bản. Không có bằng chứng thao tác khắc phục của con người trong replay.
- Nguyên nhân đã biết: fault generator của harness. Giả thuyết vận hành để điều tra: provider suy giảm/overload; chưa có dữ liệu chứng minh root cause hạ tầng cụ thể và không gán nguyên nhân cho một cá nhân.
- Điều làm tốt: hai cửa sổ bắt sự cố kéo dài, không page blip/spike; thử nghiệm gateway riêng chứng minh breaker/fallback có ích. Hai thí nghiệm độc lập, không suy ra policy đã ngăn fast_burn của timeline.
- Cần cải thiện: độ trễ phát hiện tiêu thêm budget; grouping alert, phân rã tenant/model và quota cần hệ telemetry thật.
- Hành động đề xuất (owner Giang Thái Sơn): trong 1 ngày bổ sung bảng điều tra tenant/model và kiểm chứng fallback; trong 3 ngày thử deadline tổng/quota token; trong 7 ngày diễn tập mất provider, dedup alert và kiểm tra action item. Đây là kế hoạch sau lab, chưa được triển khai hay coi là kết quả đã đo.

## Ghi chú dùng AI

OpenAI Codex đã đọc yêu cầu, viết policy/alert/báo cáo, chạy các thí nghiệm và tổng hợp số liệu theo yêu cầu người học. Không mô tả đây là bài tự viết độc lập. Số liệu đối chiếu trực tiếp với JSON/CSV/JSONL do harness tạo; p95 tính lại từ log; kiểm tra SHA-256 frozen và meta. Không sửa tay `results/`, không đổi SLO, không nhận diện tên scenario trong policy.
Bản starter qua 5 smoke tests; policy hoàn thiện qua 7 kiểm tra hành vi (retry/jitter, refill và tranh chấp token, probe breaker, recovery admission) và hai test HTTP/GenAI/auth áp dụng cho mọi policy. Ba smoke tests còn lại trong đề cố ý giả định starter (outage phải 503, alert phải gây noise, report phải trống), nên không dùng kỳ vọng đó để đánh giá bài hoàn thiện. Burn replay, fairness/ramp và `labkit` là kiểm tra tích hợp của bản cuối.

Tái chạy trên PowerShell tại thư mục repo:
```powershell
$env:PYTHONUTF8 = "1"
.\.venv\Scripts\python.exe check_setup.py
.\.venv\Scripts\python.exe lab.py all
.\.venv\Scripts\python.exe -m pytest -q tests/test_smoke.py -k "gateway_streams_and_logs_genai_span or bad_key_is_401"
.\.venv\Scripts\python.exe -m labkit
```
Kết quả chỉ là tự kiểm trên laptop, không cam kết điểm chấm lại. Repo hiện tại chưa được commit/push bởi lượt làm bài này; nộp LMS cần URL repo private, SHA commit cuối và quyền đọc của giảng viên theo `SUBMISSION.md`. Bài riêng `assignments/otel-jaeger/` và demo Docker không thuộc A–E.
