# Báo cáo Day 25: SRE cho dịch vụ LLM

Họ tên: Nguyen Thi Thanh Binh · MSSV: 2A202603497 · Máy đo: macOS-27.2.1-arm64 (8 cores), Python 3.12.2

Mọi số liệu dẫn kèm đường dẫn tệp trong `results/`.

## Phần A: SLI, SLO và baseline

**A1.** SLI đã chọn:
- **TTFT (Time To First Token)** p95 ≤ 800 ms (`ttft_p95_ms: 800` trong `submission/slo.json`).
- **Availability** ≥ 99% (`availability: 0.99` trong 30 ngày).
- **Lý do tách TTFT và TPOT:** Với streaming LLM (SSE), người dùng cảm nhận độ trễ phản hồi đầu tiên qua TTFT (phụ thuộc vào queueing, prefill, network/retry), còn tốc độ đọc token tiếp theo phụ thuộc vào TPOT (Time Per Output Token, phụ thuộc vào decode slot và độ dài output). Gộp thành một con số latency tổng sẽ che khuất việc model bị nghẽn hàng đợi (TTFT tăng vọt) khi output ngắn, hoặc ngược lại.

**A2.** Từ `results/baseline.requests.jsonl` (137 request), sắp xếp `ttft_ms` và lấy phần vị thứ 95 (`idx = int(0.95 * (N - 1))`) cho ra **178.5 ms** (khớp với `179.1 ms` trong `results/baseline.json` theo công thức nội suy tuyến tính, `success_rate = 0.9927`, `meets_slo = True`).

**A3.** Error budget 30 ngày với availability 99% (tỉ lệ lỗi cho phép = 1% = 0.01):
- **Theo phút:** `30 * 24 * 60 * 0.01 = 432 phút` (7 giờ 12 phút) downtime tương đương.
- **Theo số request lỗi ở 300 req/phút:** Tổng request 30 ngày = `30 * 24 * 60 * 300 = 12,960,000` request → error budget = `12,960,000 * 0.01 = 129,600` request lỗi.

## Phần B: Resilience dưới chaos

**B1.** Bảng trước/sau (`results/before/chaos.json` so với `results/chaos.json`):

| Thay đổi | errors: success / p95 / amp | outage: success / p95 / amp | ratelimit: success / p95 / amp |
|---|---|---|---|
| starter (`results/before/chaos.json`) | 0.7681 / 156.7 ms / x1.0 | 0.0 / None / x1.0 | 0.8519 / 280.5 ms / x1.0 |
| `max_attempts=3`, `backoff_delay` + `is_retryable` + `CircuitBreaker` + `fallback_model="fallback-small"` (`results/chaos.json`) | **1.0** / 213.4 ms / x1.29 | **1.0** / 181.6 ms / x1.261 | 0.8889 / 1869.0 ms / x1.506 |

**B2.** Status được retry: `429` và `5xx` (`status == 429 or status >= 500` trong `is_retryable`). Đây là các lỗi tạm thời (quá tải, rate limit, lỗi server nhất thời). Không retry `4xx` khác (`400`, `401`, `403`, `404`) vì đó là lỗi phía client/xác thực/sai tham số — retry sẽ luôn thất bại, lãng phí tài nguyên và khuếch đại tải vô ích.

**B3.** Đánh đổi `retry-after` với TTFT ở `ratelimit`: Khi provider trả `429` kèm `retry-after`, việc chờ đúng `retry-after` giúp cứu `success_rate` (tăng từ 0.8519 lên 0.8889) nhưng đẩy `p95 TTFT` lên **1869.0 ms** (> 800 ms SLO), làm `good_rate` còn 0.8148. Trong `backoff_delay`, ta giới hạn trần delay (`min(0.6, max(delay, retry_after_s))`) để vừa tôn trọng `retry-after` ở mức hợp lý vừa tránh một lần retry tự làm vỡ SLO TTFT; nếu vượt quá ngân sách thời gian thì nên shed/fail-fast thay vì chờ quá lâu.

## Phần C: Công bằng giữa tenant và load shedding

**C1.** Provider có ~15 req/s capacity (`main-large` 6 slot + `fallback-small` 12 slot). Với 3 tenant (`shop`, `bank`, `batch`) và kịch bản `noisy` spam 30 req/s trong khi `shop` cần 5 req/s:
- Chọn `tenant_rate_per_s = 10.0` và `tenant_burst = 10` để mỗi tenant bình thường (`shop` 5–8 req/s) không bị chặn kể cả khi có burst ngắn, đồng thời chặn `noisy` ở tối đa 10 req/s để tổng tải vào provider (`5 + 10 = 15 req/s`) nằm trong ngưỡng capacity.
- Chọn `max_inflight = 10` và ngưỡng `recent_p95_ttft_ms > 750.0` để chặn hàng đợi phình to trước khi vỡ SLO 800 ms.

**C2.** Trả `503` sớm (load shedding) tốt hơn xếp hàng vì khi hệ thống đã quá tải, xếp hàng chỉ làm tăng thời gian chờ cho *tất cả* request (kể cả request hợp lệ), khiến mọi request đều quá 800 ms và goodput sụp đổ. Với token bucket + shedding (`results/fairness.json`), `shop` giữ được **good_rate = 0.9722**, **p95 TTFT = 309.1 ms**, trong khi `noisy` bị giới hạn còn **good_rate = 0.3344**.

**C3.** Bản production nhiều replica cần:
- **Redis + Lua script nguyên tử** (atomic) để chia sẻ trạng thái token bucket giữa các gateway replica mà không bị race condition.
- **Giới hạn theo token (ITPM/OTPM)** thay vì chỉ theo số request, vì một prompt dài 8k tokens tiêu tốn tài nguyên prefill/KV-cache gấp nhiều lần prompt ngắn.

## Phần D: Capacity, đầu gối, Little's law

**D1.** Từ `results/ramp.csv` và `results/ramp_meta.json`:
- Trước khi có shedding (`max_inflight=1000`), khi offered load vượt quá đầu gối (~15 req/s), hàng đợi tăng khiến p95 TTFT vượt 800 ms và goodput sụt mạnh.
- Sau khi bật shedding (`max_inflight=10`), đầu gối nằm quanh **16 req/s** (`goodput = 14.83`, `p95 TTFT = 403.4 ms`, `good = 0.8476`). Khi tăng lên **28 req/s**, goodput vẫn giữ phẳng ở **15.17 req/s** (≥ 80% `max_goodput_rps`) và `p95 TTFT = 489.5 ms` (< 800 ms).

**D2.** Kiểm định Little's Law ($L = \lambda \cdot W$):
- Ở mức tải `16 req/s`, goodput $\lambda \approx 14.83\text{ req/s}$, thời gian xử lý trung bình $W \approx 0.4\text{ s}$ (TTFT p95 = 403.4 ms) $\Rightarrow L = 14.83 \times 0.4 \approx 5.93$ request đang xử lý đồng thời, khớp với **6 decode slot** của `main-large`.

**D3.** Số replica cho **60 req/s**:
- Giả định mỗi cặp gateway + provider xử lý an toàn ở **15 req/s** (dưới đầu gối 16 req/s, giữ p95 TTFT < 500 ms).
- Số replica tối thiểu: $60 / 15 = 4$ replica. Thêm 1 replica dự phòng N+1 cho bảo trì/sự cố $\Rightarrow$ **5 replica**.

## Phần E: Cảnh báo, runbook, postmortem

**E1.** Cấu hình trong `submission/alerts.json` (error budget 30 ngày = 1%):
- `fast-burn-page` (`severity: "page"`, `long_window_min: 60`, `short_window_min: 5`, `burn_rate: 14.4`): đốt **2% budget trong 1 giờ** ($14.4 \times 1 / 720 = 2\%$).
- `slow-burn-page` (`severity: "page"`, `long_window_min: 360`, `short_window_min: 30`, `burn_rate: 6.0`): đốt **5% budget trong 6 giờ** ($6 \times 6 / 720 = 5\%$).
- `chronic-ticket` (`severity: "ticket"`, `long_window_min: 1440`, `short_window_min: 120`, `burn_rate: 1.0`): đốt **100% tốc độ budget** (1x trong 24 giờ), tạo ticket theo dõi mà không page.
- Kết quả chạy lại trên 30 ngày (`results/alerts.json`): `fast_burn_paged: True`, `slow_burn_paged: True`, `chronic_ticketed: True`, `chronic_paged: False`, `blip_paged: False`, `noise_pages: 0`.

**E2.** Runbook cho cảnh báo `fast-burn-page`:
1. **Xác nhận:** Kiểm tra dashboard tỷ lệ lỗi 5xx/429 và TTFT p95 theo model (`main-large` vs `fallback-small`) và theo tenant (`shop`, `bank`, `batch`).
2. **Khoanh vùng:** Nếu lỗi tập trung ở `main-large`, kiểm tra trạng thái `CircuitBreaker` (đã mở chưa) và provider health. Nếu lỗi do 429 từ một tenant spam, kiểm tra `TokenBucket` và `should_shed`.
3. **Giảm nhẹ (Mitigation):** Chuyển lưu lượng sang `fallback-small` nếu circuit breaker chưa tự chuyển; hạ `max_inflight` hoặc `tenant_rate_per_s` cho tenant gây nhiễu để bảo vệ `shop`.
4. **Leo thang:** Nếu cả `main-large` và `fallback-small` đều lỗi, liên hệ nhà cung cấp LLM và bật chế độ trả lời rút gọn/bảo trì.

**E3.** Postmortem sự cố `fast_burn` (không đổ lỗi):
- **Tóm tắt:** Cảnh báo `fast-burn-page` kích hoạt khi tốc độ đốt error budget vượt 14.4x trong cửa sổ 1 giờ và 5 phút, đe dọa tiêu thụ > 2% budget tháng.
- **Nguyên nhân gốc rễ:** Model chính (`main-large`) gặp lỗi/suy giảm năng lực đột ngột hoặc một tenant gửi tải vượt ngưỡng gây nghẽn hàng đợi, làm tăng tỷ lệ lỗi 5xx/429 và đẩy TTFT vượt SLO 800 ms.
- **Tác động:** Một phần request của khách hàng bị lỗi hoặc vượt ngưỡng TTFT 800 ms trong thời gian sự cố trước khi circuit breaker và load shedding ổn định lại lưu lượng.
- **Điều làm tốt:** Cảnh báo multi-window bắt đúng sự cố nhanh mà không bị nhiễu (`noise_pages = 0`, `blip_paged = False`); circuit breaker + fallback model + token bucket giữ được goodput cho tenant ưu tiên (`shop`).
- **Hành động khắc phục:** (1) Tinh chỉnh ngưỡng `max_inflight` và `tenant_rate_per_s` theo capacity thực tế; (2) Bổ sung giới hạn theo token (ITPM) cho bản production; (3) Tự động hóa kiểm thử chaos định kỳ.

## Ghi chú dùng AI

Đã sử dụng trợ lý AI để hỗ trợ viết và tinh chỉnh `submission/policy.py`, `submission/alerts.json` và tổng hợp số liệu cho `submission/REPORT.md`. Toàn bộ số liệu và ngưỡng đạt yêu cầu đã được kiểm chứng trực tiếp bằng cách chạy `make test`, `make baseline`, `make chaos`, `make fairness`, `make ramp`, `make burn`.
