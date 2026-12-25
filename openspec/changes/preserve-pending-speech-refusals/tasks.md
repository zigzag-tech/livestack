## 1. Keep the provider outcome

- [x] 1.1 Reproduce the write and close race through the real router and a loopback WebSocket.
- [x] 1.2 Stop writing on a closed upstream and process buffered frames with the ordinary protocol handler. Exercise a refusal and committed final.
- [x] 1.3 Verify the client response and the recorded cause in the original suite order. Require an idle listener after the server has processed close.
- [ ] 1.4 Verify guarded deployment and observed traffic before archiving.

The two real-socket controls both failed on the original router with an error in place of the first queued acknowledgement. Both passed after closing the writer independently. On the isolated Linux worker, all 55 WebSocket and restart checks and all 539 checks in the broader original order passed, including 13 subtests. All 22 capability specs and the proposed change validated. No production restart guard was relaxed.
