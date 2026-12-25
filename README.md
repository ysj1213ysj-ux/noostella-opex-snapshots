# Noostella OpEx Daily Snapshot Archive

미국 주식·ETF 옵션 만기(OpEx) 분석용 **공개 시장 일일 옵션 스냅샷 저장소**입니다.

- **개인 데이터 없음**: 매매 장부(`buy_lots`), 계좌 정보, API 키, 내부 소스코드는 일절 포함되지 않습니다.
- **수집 대상**: 공개 미국 티커 48종목 (지수·섹터 ETF 6 + 메가·대형 21 + 중소형·고베타 21)
  - 월간 OpEx 타깃 스냅샷 + 추가 API 호출 없는 근월 주간(`weekly_snapshot`) 만기 동봉
- **자동 수집 일정**: GitHub Actions 무료 크론 (월~금 `21:25 UTC`, 미국 정규장 마감 직후)
- **출력 경로**: `snapshots/latest.json`, `snapshots/YYYY-MM-DD.json`
- **429 방어**: 종목 간 `0.8~1.2초` 랜덤 지연 · 백오프 재시도 · 연속 5회 실패 시 조기 중단 · 0건 실패 시 `latest.json` 덮어쓰기 차단

Noostella 앱의 `Noostella Trade → 옵션 만기·시트 → GitHub 동기화`에서 `ysj1213ysj-ux/noostella-opex-snapshots`로 1클릭 병합할 수 있습니다.
