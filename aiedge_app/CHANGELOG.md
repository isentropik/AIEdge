## 0.2.0-dev182

- Read and validate recognition evidence without reserving the capture database writer. If capture changes the snapshot, recognition retries from committed evidence.
- Reuse the verified capture ledger revision when checking publication. A failed capture still leaves a durable gap and can resume at a later scheduled slot.
- Use verified fine-dial travel for Energy while the absolute register is held after a full reading. Keep the original measurement time when successive crops leave a turn unresolved.

## 0.2.0-dev181

- Read the full width of the 10,000 ft³ pointer against its printed marks when its shaft center conflicts with the neighboring dial. Require independent support from the 1,000 ft³ pointer, its fixed graduations and the other dials.
- Keep the last verified Energy total and measurement time when two consecutive photos leave the turn count ambiguous. Count new movement only after the next supported interval.

## 0.2.0-dev180

- Give late photo bodies and verified range reads one bounded completion window. Verify automatic recovery in its write transaction and record readiness and review times separately.
- After a retained transfer failure, process the first returning crop without waiting for the queued full photo. Recover the register when two photographed pointers agree and the fine dial still fits. HA Energy can count independently supported movement between later photos. An unresolved transfer contributes no gas.

## 0.2.0-dev179

- After a failed camera connection check, retry on the next scheduled interval and reserve time to record the failure.
- Recover a meter baseline from two independently bracketed pointer tips in a returning full photo. Start counting Energy on supported intervals after the interruption.

## 0.2.0-dev178

- Keep the last verified HA Energy total and its measurement time available while the next scheduled photo is being processed on the same uninterrupted meter track.

## 0.2.0-dev177

- Recover an absolute reading when a photo shows the full pointer tip between two printed marks and the adjacent dial independently corroborates it. Keep consumption across capture failures unknown.
- Use the matching fine-dial crop to narrow each feasible register range before selecting a new estimate from a full photo.

## 0.2.0-dev176

- Publish supported usage from each verified dial crop while the full-register reader processes queued originals. A matching JPEG can narrow the reading for its exposure. Capture gaps and ambiguous turns start new usage intervals.

## 0.2.0-dev175

- Start measuring relative usage at the first supported fine-dial position. When a full photo establishes the register position, retain every compatible turn offset and the usage already measured. A capture break or ambiguous turn still starts a fresh interval.
- While recognition is processing newer captures, publish the latest completed observation with its original timestamp if it is fresh and every intervening capture is continuous.

## 0.2.0-dev174

- Recover observed gas consumption from calibrated photos and intervening fine-dial observations when their relative turn count is unique. Start a new observed interval after an ambiguous step or capture failure.

## 0.2.0-dev173

- Publish tracked gas consumption for HA Energy with the existing meter message. Start a fresh baseline after a break or stale reading and persist the counter across restarts. The meter and its historical readings remain available separately.

## 0.2.0-dev172

- Release confirmed, camera-queued originals to the background downloader at the next capture deadline. Check readiness before the next exposure. Count completed intervals without a photo and credit verified late originals at their exposure times.

- Recover two remaining pieces of a stalled scheduled photo concurrently when the next capture is near. Verify the complete packet before committing it.
- Continue partial daily usage from verified fine-dial movement while the relative tracker awaits a full anchor. Start a new movement interval after a failed capture.
- Limit checkpoint invalidation to segments whose observations or opening boundary changed.

- Save the accounting state with each verified photo. After a restart, validate that checkpoint and process subsequent photos while preserving unresolved capture gaps.

## 0.2.0-dev171

- Recover the absolute meter when the 10,000 ft³ pointer overlaps a graduation. Check the visible tip against three printed marks and require the adjacent dial to corroborate the register position.
- Use the same measured photo center when an original arrives after its fine-dial crop. Constrain the current meter range using recent verified originals and continuous intervening readings. Preserve unknown consumption across an outage.

## 0.2.0-dev170

- Preserve a missed capture when the database is locked before the request. Resume scheduled capture once the writer clears and the ledger confirms the previous request finished.
- Recover a held meter reading using two independently saved full photos and the intervening dial readings. A wall-clock adjustment between adjacent exposures can advance the absolute meter when the camera clock and dial positions rule out an extra turn.

## 0.2.0-dev169

- Reuse verified chart rates for a held meter photo when the daily movement archive is unavailable.
- Preserve the missed photo and try the next scheduled slot once after a transient database conflict before a capture request. Record the SQLite code and capture phase for database failures.

## 0.2.0-dev168

- Show the prior day's capture-gap markers after midnight by looking them up with the sourced meter photo when the opening balance has no photo ID.

## 0.2.0-dev167

- Reconcile chart levels and rate ranges using saved dial measurements across time scales.
- Browse a retained date and keep the period picker open during live updates.
- Show the source time of an older tracked total. Give background originals the available idle transfer time and defer JPEG requests when a short lighting or idle slot is about to end.

## 0.2.0-dev166

- Use photographed slow and fine dial movement to bound an hourly rate across an interior capture gap.
- Use measured ten-minute volumes and the latest photographed fraction of the hour for the Day rate and cumulative band.

## 0.2.0-dev165

* Update today's point and timestamp in meter reading history as the overview receives readings. Keep the selected period and daily closing readings.

## 0.2.0-dev164

* Reconnect an open dashboard to Home Assistant after its add-on session expires, keeping the selected chart in place.

## 0.2.0-dev163

* Resume an interrupted compact-photo download at the first missing byte. Use measured response time to budget retries within the existing 30-second deadline. Verify the complete packet before saving the photo.
* After a slow transfer, allow the next camera status response its full ten-second window. During transfer recovery, use the first retry delay for one passive status recheck if the connection times out waiting for headers.
* Include a later verified original in the capture-history API and the failed request's recovery record when the camera clock and timestamps identify one exposure. Preserve the original failure and unknown usage.

## 0.2.0-dev162

* Recover the absolute gas meter after a capture gap when both register pointers can be read against their printed graduations. Preserve the failed exposures and their unknown usage.

## 0.2.0-dev161

- Let the hot backup copy at disk speed between capture writes. Give scheduled photos and queued originals priority whenever they use storage.

## 0.2.0-dev160

- Give scheduled capture priority during hot snapshot preparation. Pace staged database and photo I/O and avoid a second full read of the snapshot when building its checksum manifest.
- Record the time to locate the newly stored photo and commit its capture outcome when a cycle overruns.
- Reuse validated capture history across ordinary committed photos. Changes to attempts, outcomes or recovery evidence invalidate it transactionally. Continue checking the latest event before every request.

## 0.2.0-dev159

- Keep scheduled capture running during Supervisor backups. Each hot backup includes a verified snapshot of the capture ledger, meter and archive checkpoints, saved setup, and photo evidence.

## 0.2.0-dev158

- Defer a saved-photo acknowledgement until at least 1.25 seconds remain in the download window. Keep the verified queue identity across a deferral and check the head again after any uncertain POST or add-on restart.
- Record how each saved-photo acknowledgement was resolved and whether a failed request finished sending before its response timed out.

## 0.2.0-dev157

- Clear the original-download warning on verified progress or a confirmed empty queue in either download worker. Keep capture failures separate.
- Identify failed original requests by operation, phase, available frame and queue sequence, byte offset, and timing. Yield when the request budget has already elapsed before dispatch.

## 0.2.0-dev156

- Shorten the checks before each scheduled capture on large ledgers. Preserve pending attempts, unknown gaps, receipt validation and the freshness-rejection limit.
- Read the fixed event-mode pipeline identity without waiting behind image recognition. Record admission phases, the exposure time and response-header time for late captures.

## 0.2.0-dev155

- Give scheduled dial photos priority over background original downloads during slow camera exchanges. Recheck an empty original queue when a new original is advertised or after one minute.
- Record the capture stages for each missed start deadline in the add-on journal.

## 0.2.0-dev154

- Rebuild saved gas charts on the first load after an add-on update. Server and browser caches still work across restarts of the same release.

## 0.2.0-dev153

- Recover an hourly rate from saved dial photos when Home Assistant history cannot bracket the hour. The replay checks published meter readings and stops at recorded capture gaps.
- Give short whiskers visible horizontal caps on narrow Day charts.

## 0.2.0-dev152

- Constrain the daily cumulative range with the hourly rates on either side of each reading.

## 0.2.0-dev151

- Use the volume bounds measured from the dial photos for both the cumulative band and the interval rate when they agree with the meter readings.

## 0.2.0-dev150

- Keep the measured first hour's lower bound when consecutive readings bracket midnight and identify the first daily observation. Recorded capture failures still interrupt the chart.

## 0.2.0-dev149

- Reopen a historical meter reading with the full-register photo identified by that reading. This preserves the slower-dial bounds when a newer photo has become the live meter reference.

## 0.2.0-dev148

- Use the same photo-backed hourly readings for the cumulative line and the two adjacent rates when a missed capture straddles the hour. Keep the original capture history and the ten-minute view at their original resolution.

## 0.2.0-dev147

- Keep refining the meter bounds when the two moving dials agree across photos and a full-register decode conflicts. Rebuild the chart from the same photo evidence.

## 0.2.0-dev146

- Use one photo-interpolated meter reading for the two hourly rates beside a missed hour boundary. The estimated dots preserve the original capture gap.

## 0.2.0-dev145

- End the previous day's purple line at its closing total and start the next day at zero. Keep the measured portions of a broken hour visible on the cumulative chart.

## 0.2.0-dev144

- Keep a new photo-backed gas reading on the same Day trace when it reaches the overview before Recorder adds the display unit.

## 0.2.0-dev143

- Show the current Day chart through the latest photo-backed meter reading and include the measured portion of the current hour. Prepare history when the absolute register advances even if the tracked daily total is held.
- Recover a sparse interval's rate from two photo-backed register readings when their difference agrees with the intervening dial observations. Show one whisker for that estimate and retain the original capture gaps.

## 0.2.0-dev142

- Calculate chart rates from the fine dial's movement across successive photos. Use the slower dial to check the inferred movement and draw one whisker for each supported rate.

## 0.2.0-dev141

- Recover scheduled photos when the camera status connection stalls before sending headers. Retry only the passive status request within its original ten-second deadline and start a capture only after a validated ready reply.

## 0.2.0-dev140

- Keep scheduled checks on time while the camera reports busy and for up to a minute of lost contact after its last busy reply. Record one interruption with separate counts for busy replies and unanswered checks. Capture a fresh photo on the first ready check.

## 0.2.0-dev139

- Resume a stalled compact transfer from the retained photo. Retry interrupted reads of the same packet within one deadline and record the offset and reason if recovery fails.

## 0.2.0-dev138

- Recover the 10,000 ft³ dial when one pointer tip covers a division and both neighboring marks can be verified on the calibrated face.

## 0.2.0-dev137

- Resume scheduled capture after a busy readiness check and preserve the missed interval.
- Recover absolute meter readings from full photos when the outer pointer tip and printed divisions can be measured.

## 0.2.0-dev136

- Recover interrupted compact photo transfers from cameras that retain the same packet.

## 0.2.0-dev135

- Replay a reviewed absolute meter checkpoint from retained dial evidence and preserve the measured exposures used in recovery.

## 0.2.0-dev134

- Keep the dial positions, calibrated pointer fits and allowed register readings when a gas-meter photo expires. Meter recovery can reuse that exposure after a restart. An archived original can restore the same evidence for a previously expired photo.

## 0.2.0-dev133

- Recover the absolute meter after a capture gap when the saved full photo independently resolves a conflict between the 10,000 and 1,000 ft³ dials. Check the fitted register against the fine dial from that same exposure. The failed capture remains unknown.

## 0.2.0-dev132

- Use saved full photos to recover a chart interval when the compact captures only measured the fine dial. Surrounding dial readings must agree, and the capture history retains the failed transfer.

## 0.2.0-dev131

- When browsing an earlier hour, load that hour’s measured dial rates and separate whiskers. Show the cumulative line while the interval evidence loads.

## 0.2.0-dev130

- Use the configured meter flow limit for daily usage, recovery and reviewed photo calculations. Existing household capacity options are ignored.
- Draw the gas rate from the fine and slower dial photos and show separate whiskers for distinct feasible turn counts.

## 0.2.0-dev129

- Use the configured meter capacity and measured motion of both the fine and slower dials to bound absolute readings. Recover legacy bounds from saved observations. Retain conflicting photo evidence while reconciling the rest of the usage chart.

## 0.2.0-dev128

- Show weekly gas meter reading history. Identify older daily bounds, the last plotted usage data and loading capture history.

## 0.2.0-dev127

- Evaluate photo retention in short database reads and protect capture admission while cleanup runs.

## 0.2.0-dev125

- Recover the absolute meter from a verified saved original when the first reading after a capture break contains only the fine dial. Preserve the unknown usage during the break.

## 0.2.0-dev124

- Gas charts use the larger pointer and nearby fine-dial photos to estimate usage across a failed capture when both support quiet flow. Rates are interval averages. The original capture records and published meter readings are preserved.

## 0.2.0-dev123

- The gas meter can recover after a capture gap using a verified full photo that arrived after newer fine-dial readings. It applies subsequent observations in capture order and preserves unknown usage across the gap.

## 0.2.0-dev122

- A capture that ended with a busy camera can be reviewed and left as an unknown gap. After the camera reports ready, an operator can resume capture at the next scheduled slot.

## 0.2.0-dev121

- An operator can check the capture client's saved camera login through Home Assistant. The check reads the camera's password status and returns the two HTTP results.

## 0.2.0-dev120

- The photo capture interval is adjustable from 10 to 3,600 seconds. Existing six-second capture schedules use ten seconds while retaining their recognition settings.
- The paired camera can send the fine dial and three alignment regions at JPEG quality 25 on each capture. The app uses Home Assistant's saved meter calibration to verify the camera profile and all four crop boxes in event recognition mode. Other configurations continue to request full photos.
- Full originals captured at startup, on recovery and once per minute download in resumable 1,024-byte chunks. Each receipt binds the original to its exposure. If a compact transfer fails, the recovered original is kept separately and the measurement gap stays open.
- Capture history shows the actual fine-dial crop when a full photo is unavailable.

## 0.2.0-dev113

- Record unexpected capture HTTP response codes. A transient response can recover on a fresh scheduled capture after readiness checks. An older unclassified HTTP failure can be reviewed while its exposure stays unknown.
- After a capture break, use the mutually consistent bounds from a complete meter photo to re-establish the displayed register estimate.
- Show supported partial-hour rates and their cumulative lines. The chart identifies partial coverage and keeps missing clock readings open.

## 0.2.0-dev112

- Keep a verified meter estimate and its bounds with the capture ledger when a full photo expires. Historical charts can use the saved estimate after a restart.
- When a pointer covers a printed division, check its position against the visible divisions on either side.
- Preserve the shared clock-hour bounds on the one-hour chart. Allow recovery from an original expired JPEG whose hash matches a saved capture.

## 0.2.0-dev111

- Position recovered cumulative runs on the same daily baseline. Use the measured dial travel between the outer readings to bound a restart when a clock reading is missing. Show the minimum supported movement on inspection when it exceeds the archived increase. Keep the missing rate intervals open.
- When a day's first capture arrives late, start its partial cumulative total with measured dial travel from that exact exposure to the first ten-minute boundary.

## 0.2.0-dev110

- Recover meter position after a transfer gap using two visible scale marks in a saved photo. Retain the failed transfers in the capture history.
- Recover supported chart intervals from their bounding readings and fine-dial travel. Carry cumulative totals and their bounds backward from a measured closing point. Keep separate totals on each side of midnight.

## 0.2.0-dev109

- Browse gas history with one-tap time scales, a period picker, arrows, swipe and Latest. Align both gas chart axes to faint horizontal gridlines. Show point values on inspection and show the cumulative estimate with its supported range. Remove the extra midpoint guide.

## 0.2.0-dev108

- Show average gas rate in ft³/h over intervals sized to the selected chart window. Use ten-minute meter differences for the last hour and keep unsupported intervals open.

## 0.2.0-dev107

- Recover a missing hourly opening register from the preceding hour's absolute reading and measured use. Show the subtraction and how the opening reading was calculated when inspecting the green dot.

## 0.2.0-dev106

- Plot cumulative estimates at clock hours and connect consecutive supported readings with straight lines. Shade the supported cumulative range and mark its midpoint. Show each completed hour's meter difference as a green dot. Keep missing hourly points open and reset each calendar day at midnight.
- Recover a missing hourly register estimate from nearby retained meter photos and the dial observations bracketing the hour. Show the subtraction and the supported usage range when inspecting the green dot.

## 0.2.0-dev105

- Allow bounded extra time for progressing JPEG transfers and passive readiness checks. Recover a register reading from indexed dial photos after a gap while preserving unknown usage.

## 0.2.0-dev104

- Show uncertainty for tracked fine-dial movement and usage between saved readings. Reconnect clock-only chart breaks when independent capture records rule out a missed turn.

## 0.2.0-dev103

- Plot saved fine-dial movement during partial coverage. Clip the trend at recorded gaps and show tracked movement for the selected window when bounded intervals predate recovery.

## 0.2.0-dev102

- Estimate the absolute register from a verified photo and saved fine-dial movement. Show its bounds and measurement time separately. Preserve unknown usage across gaps.

## 0.2.0-dev101

- Recover the absolute gas register at 100 ft³ resolution when saved dial photographs independently resolve a coarse pointer across zero. Keep the measured time, last fine register and unknown consumption gaps separate.

## 0.2.0-dev100

- Count partial daily usage from verified fine-dial movement when coarse register readings conflict. Preserve unobserved intervals and independent daily bounds.

## 0.2.0-dev99

- Track observed fine-dial movement across zero and retain supported full-day limits when a later register turn conflicts. Unknown capture gaps stay recorded.
- Recover from a reset with verified transport evidence on a later capture slot. An older reset requires a reviewed continuation.
- Show the last measured interval during capture holds with its date and time.

## 0.2.0-dev98

Gas used today can recover earlier saved movement when the current accepted capture has no absolute meter bounds. Its measurement time stays with the last supported dial position.

## 0.2.0-dev97

- Recover Gas used today from saved fine-dial movement when the nominal absolute register loses a candidate. Keep hourly measurement times, separate bounds and unknown capture gaps.

## 0.2.0-dev96

Render the daily meter trend through its hourly observations, with independent bounds and breaks verified against stored capture continuity.

## 0.2.0-dev95

Show saved meter movement back to the midnight bracket on the Today chart. Keep historical bounds independent and mark any change of estimate basis.

## 0.2.0-dev94

- Gas used today follows the accepted meter reading from a saved daily starting value. Changes to the uncertainty bounds have their own measurement time.
- The Today chart uses the same movement-based estimate as the headline. Unknown intervals retain their uncertainty.

## 0.2.0-dev93

- Edit saved lighting and image controls locally and apply them explicitly.
- Give interval gas use its own chart axis and simplify the hover label. Use compatible saved hourly limits when available.

## 0.2.0-dev92

- Open Lighting and Image with the last saved controls, including while capture is busy. Show a dated backup when available on upgrade.
- Place interval usage and its whiskers at each interval close. Align hover, touch, and rolling-window time labels with those endpoints.

## 0.2.0-dev91

- Recover the hour and all four quarters from baseline saved comparisons when optional slow-dial extrema conflict.
- Combine cumulative gas use and interval whiskers under one time filter. Keep compatible saved readings visible during history refreshes.

## 0.2.0-dev90

- Draw daily usage and its bounds from actual hourly readings and the latest event. Mark breaks in published estimates at their actual times on the axis. Smooth the recent interval curves and show the measured values in tooltips.

## 0.2.0-dev89

- Simplify the gas overview on phones with clock-aligned time axes, on-chart inspection and lighter cumulative uncertainty shading.

## 0.2.0-dev88

- Show the recent period’s nominal use above its bounds. Plot the midpoint for each interval with a shaded bounds ribbon.
- Keep cumulative bounds visible across compatible readings, including the uncertainty between meter events spanning a gap. The estimate line still breaks at those gaps.

## 0.2.0-dev87

- Group the absolute meter reading above Gas used today in one card. Give the cumulative and recent charts more plotting space. Simplify the cumulative stroke within one screen pixel and saved bounds while retaining isolated readings and recorder gaps.
- Inspect clock-aligned usage intervals for the last 1, 6, 12 or 24 hours from published meter ranges. Show partial coverage where there is no upper bound.
- Open Setup directly at Meter and units with the saved choices. Redo setup is available only on step one and starts fresh meter and calibration choices using the saved reference.

## 0.2.0-dev86

- Inspect the cumulative graph one hour at a time. Show a conservative usage range for each measured interval and keep its daily total and source time visible.
- Open Setup to review saved settings or restart the wizard with the current choices selected. Existing gas installations can use the configured gas output and saved number format.

## 0.2.0-dev85

- End the cumulative gas graph at the headline's measured event. Show a separate point until recorder history supports a connecting line.

## 0.2.0-dev84

- Plot the day's recorded cumulative gas estimates with their bounds, and show the last four 15-minute usage ranges as lines. Inspect individual readings with a pointer, touch, or keyboard.

## 0.2.0-dev83

- Show where the daily estimate falls between its bounds and compare four 15-minute gas ranges on a shared scale. Both charts use the readings already loaded by the overview.

## 0.2.0-dev82

- Load the gas overview independently of capture diagnostics and the photo gallery. A failed refresh keeps the last received gas readings visible with their original measurement times and a stale notice until the next successful update.

## 0.2.0-dev81

- Simplify gas readings on the overview, preserve full sensor values and event IDs in details, and improve small-screen and keyboard layouts.

## 0.2.0-dev80

- The AIEdge overview brings the daily estimate, absolute meter reading, recent intervals and saved gas history together. Readings retain their measurement time and uncertainty.

## 0.2.0-dev79

- When a later meter reading conflicts, show the last supported full-day midpoint and unresolved bounds as stale at their original measurement time. Recover them from the saved daily readings after a restart and begin a new day at local midnight.

## 0.2.0-dev78

- Recover Gas used today from the saved readings on both sides of midnight when fine register turn counts conflict. Use the coarse register and measured segment bounds, check the five-foot dial for forward movement within the rate limit, and keep the original measurement time and unresolved gaps.

## 0.2.0-dev77

- Expose a retained absolute Gas meter reading in ft³ at the dial's available precision. Its attributes include candidate bands, coverage and the meter event. Checkpoint each accepted reading across restarts and reject backward changes, implausible jumps and unsupported whole turns.

- Add one default numeric estimate for gas used today. A failed daily calculation holds the last estimate with its measurement time. Qualified segment readings can advance it during partial coverage. The retained estimate survives reconnects and starts each local day at its midnight opening balance. The other new gas sensors are opt-in. Check the coarse register against a durable previous reading before publishing a cumulative total.

## 0.2.0-dev76

- Organize the app Overview by usage period. Show the photo assumption, unresolved bounds and actual measurement times, with expandable 15-minute readings and source details.

## 0.2.0-dev75

- Carry the reviewed photo range forward with saved five-foot dial readings. Show the review assumption and the independent unresolved bounds at their measurement times.

## 0.2.0-dev74

- Display a reviewed photo-supported range at its own meter event alongside the ongoing unresolved bounds. Each photo comparison has an explicit movement allowance.

## 0.2.0-dev73

- Show independently verified register bounds for usage since capture resumed when fine dial comparisons conflict. Preserve the original start, measurement time and unknown gaps.

## 0.2.0-dev72

- Continue looking for accepted meter readings across empty calculation windows. Bound unknown usage using qualified endpoints and the existing capacity limit.

## 0.2.0-dev71

- Compare saved readings around potential missed turns. Show a separate estimate for reviewed movement intervals when their sources still match and both endpoint photos are available.

## 0.2.0-dev70

- Publish an independent saved-reading range from the reviewed capture-resumption anchor, without waiting for midnight or a full hour. Preserve unknown gaps and show actual start/through times in the app and MQTT.

## 0.2.0-dev69

- Recover an interrupted capture when restart advances the reading context to the next unsaved event. Preserve the original attempt and unknown gap, retain all conflict checks, and bind readiness to the current context.

## 0.2.0-dev68

- Reconcile a sole abandoned capture intent at startup into an append-only unknown interruption; resume only after the existing fresh readiness and ledger/context gates. Never replay the interrupted request or fill its usage gap. Conflicting events, additional unknowns, hard faults, clock inconsistencies and active requests remain held.
- Log failure-journal commit errors without credentials or response bodies.

## 0.2.0-dev67

- Calculate since-recovery from its saved origin using bounded chunks and an in-memory checkpoint, independent of the rolling daily window. Preserve unknown gaps; restart rebuilds from the ledger. Chunk bounds are conservative and may be wider than a whole-history solve.

## 0.2.0-dev66

- Give daily and since-recovery refinements independent bounded calculation budgets.
- Apply explicitly reviewed, source-verified intermediate photo sectors to daily ranges without changing accepted readings or unknown gaps.
- Protect reviewed photos from ordinary expiry; reject invalid evidence and retain conservative fallback ranges.

## 0.2.0-dev65

- Batch saved-reading validation and read only the existing comparison endpoints.
- Compute equivalent band intersections and recheck only affected branch constraints.
- Recover since-recovery ranges within the existing calculation limits; preserve source binding, unknown gaps and conservative fallback.

# 0.2.0-dev64

- Show acknowledged daily estimate, unresolved bounds and five recent ranges in the app, with measurement times and unavailable/expiry handling.
- Add Settings controls for ordinary photo history and storage, with restart-free persistent saves and stale-edit protection.
- Preserve every existing gap endpoint independently of the ordinary budget; report existing missing photos and protected storage separately. Protected evidence is not subject to an automatic total-size cap.
- Keep the latest capture, review/reference/manual protection and archive/accounting watermarks. Never rewrite measurement history.
- Clarify current-segment consumption and photo-expiry wording. Existing HA entity IDs, MQTT discovery and accounting calculations remain unchanged.

# 0.2.0-dev63

- Publish a separately labeled, assumption-based lower-bound daily estimate alongside unchanged unresolved bounds. Same endpoint and availability; no ledger or gap changes. Not a calibrated prediction.

## 0.2.0-dev61

- Tighten recent-hour and quarter ranges with bounded source-bound slow-dial extrema comparisons. Preserve unknown gaps and existing empirical allowances.

# 0.2.0-dev60

- Constrain each recent quarter against the full saved hour, including evidence across its boundaries. Preserve unknown gaps, source identities, configured bounds and fail-closed work limits.

# 0.2.0-dev59

- Publish independent rolling-hour and four adjacent 15-minute saved-reading ranges with actual endpoint times. Preserve all historical unknown gaps and existing daily/elapsed results. Missing boundary, identity or work-budget evidence withholds the new result.

# 0.2.0-dev58

- Remove redundant full-ledger validation during timeout continuation; batch historical event existence checks. Preserve pre/post-readiness checks, unknown gaps, deadline and backoff policy.

## 0.2.0-dev57

- Add opt-in, format/pipeline-bound empirical daily constraints using saved inference, a household capacity ceiling and a minimum 6 ft3 relative slow-dial allowance within tested one-hour/27-ft3 scope. These are conditional estimates, not certified accuracy.
- Publish a separate elapsed range from an explicitly selected saved event. Never label elapsed use as calendar-day use. Keep original source timestamps and unknown gaps.
- Default disabled; no ledger migration or camera/network changes. Missing, contradictory or over-budget evidence retains the wider baseline. A separately completed elapsed calculation can survive a daily-only budget fallback.

# 0.2.0-dev56

- Recover from durable low-space holds after capacity returns, preserving unknown capture boundaries and retaining existing storage/photo limits.

## 0.2.0-dev55

- Retain complete available gap-photo pairs across accounting interpretations and short transitions into ambiguity; do not spend the evidence budget on orphaned pairs.
- Report timestamped complete, missing-endpoint and budget-excluded gap coverage in app status. Keep the existing older-image count/byte limits, protected exceptions and unknown-gap ledger.

## 0.2.0-dev54

- Tighten daily usage using all saved reading bands and verified anchor constraints, preserving unknown gaps and existing rate bounds. Bound analysis work; retain the validated wider result if its budget is exhausted.

## 0.2.0-dev53

- Preserve the last validated daily label during a temporary capture/accounting race without republishing or changing its measurement time. Durable capture blocks, changed format/segment/day, calculation failures and expiry still withhold it. Unknown-gap accounting is unchanged.

## 0.2.0-dev52

- Reserve the bounded older-photo pool for saved images bracketing unknown gaps, clock breaks, rejected-reading runs and long capture intervals. Recheck protection before unlink, including pending retirement after restart.
- Keep latest 500 event images plus at most 250 older routine images / 64 MiB, with newest gap pairs prioritized. Existing manual/training/reference/review/archive protections remain exceptions. Never delete gap ledger records or synthesize missing JPEGs.

## MVP timeout recovery completion (dev51 revision)

- Resume durably recorded JPEG-body timeout recovery after an app restart, with a fresh readiness gate and unchanged context/evidence checks. Preserve original unknown outcomes and usage gaps.
- Conflicting timeout evidence and later hard faults remain held. No camera settings or timeout durations changed.

# 0.2.0-dev51

- Avoid applying timeout backoff twice after successful readiness and durable gap acceptance. Preserve minimum spacing, failure backoff, unknown outcomes and all recovery holds.

## 0.2.0-dev50

- Recover typed response timeouts using durable unknown gaps, readiness checks, and capped backoff; resume pending eligible recovery after app restart.
- Preserve hard holds for untyped historical timeouts, malformed responses, and integrity/configuration faults.

## 0.2.0-dev49

- Preserve daily gas ranges across verified app reading contexts with the same meter format and pipeline. Keep gap uncertainty and source provenance.

## 0.2.0-dev48

- Publish a dated daily gas usage range from the local accounting ledger.
- Limit routine capture photos while preserving measurements, reviews and archive work.

## 0.2.0-dev47

- Show the absolute gas meter register to 100 ftÃ‚Â³ resolution when all supported readings agree at that precision. Expose the current segment's start time on the gas usage range.

## 0.2.0-dev46

- Show the observed gas usage range since the current segment began, with the time of its last acknowledged positive estimate when available.

## 0.2.0-dev44

- Add transfer timings to application diagnostics. The latest eight body reads and the most recent collector body timeout are retained for the current app session.

## 0.2.0-dev43

- Retain the finite set of possible revolution counts across ambiguous intervals. Later short intervals no longer introduce turns excluded by intervening observations; later evidence can resolve retained alternatives.
- Keep genuine missing-turn uncertainty, unknown gaps, partial-observation masks, unchanged flow/error assumptions and monotonic publication. Branch/numeric limits fail closed without choosing or truncating alternatives.
- Require the branch-accounting native capability. The changed source-bound wrapper creates a future-only observation context; historical records and missing usage are not reinterpreted.
- Add portable native, ABI, restart and source-context migration regressions to required validation. This does not repair camera/Wi-Fi transfer failures or establish physical accuracy.

## 0.2.0-dev42

- Continue after newly witnessed JPEG-body timeouts under an explicit missing-image gap policy. Record validated frame/clock/hash headers and bytes delivered to the application, preserve the original unknown outcome and null consumption gap, close the failed response, and wait for fresh passive readiness before accepting the gap. A later cycle issues a new capture; it never replays the failed POST or claims its image was recovered.
- Space recovery probes and repeated body failures with 6/12/24/48/60-second backoff, never shorter than the configured cadence. Busy and transiently unreachable cameras receive passive probes only. Acceptance and the next capture occur in separate cycles on the same lifecycle worker.
- Bind immutable transfer evidence and acceptance to the exact terminal attempt, failure, full ledger, source and runtime context. Existing unknowns, header timeouts, malformed metadata, pending requests, restart-before-acceptance, storage errors, non-transient faults and three-consecutive rejection holds remain. The old held attempt needs its own explicit continuation.
- Keep firmware, radio, transport deadline and numeric publication unchanged. This repairs capture availability after this class of image loss; it does not establish or fix the underlying network/camera transfer cause or recover missed usage.

## 0.2.0-dev41

- Retry typed transient passive camera readiness failures before capture admission, with probe start intervals of 6, 12, 24, 48, then 60 seconds, never shorter than the configured capture interval. Resume new captures when readiness succeeds, without a time limit or a separate recovery worker.
- Preserve every durable failure and unknown consumption gap, all dev40 continuation records, pending/unknown capture holds and three-consecutive rejection limits. Failure to persist evidence, non-ready device state, TLS/authentication/protocol and unclassified errors still hold. Shutdown interrupts waiting and cannot be undone by readiness recovery.
- Keep numeric publication, models, calibration, firmware and camera transfer timeouts unchanged. This repairs the permanent stop after a transient readiness error; it does not repair the underlying camera/network outage or invent missing usage.

## 0.2.0-dev40

- Add an authenticated, explicitly reviewed continuation action for one terminal camera timeout. Bind acceptance to the exact attempt, durable failure boundary, complete capture ledger, runtime settings and installed recovery source, after a fresh passive readiness check.
- Preserve the original unknown outcome, every failure and image, and the unknown consumption gap. The action permits only new future captures; it neither replays the timed-out POST nor assigns usage to the outage. Publication remains blocked until a new valid event and its native accounting result are available.
- Keep the same lifecycle-owned collector parked during a hold. Explicit continuation resumes that worker; service shutdown remains irrevocable. Pending requests, other unknown failures, corrupt evidence, stale reviews, and three consecutive acknowledged rejections still hold.
- Retain append-only continuation evidence and expose the accepted unknown-gap count. Dev38 held-estimate publication and dev39 automatic passive-readiness retries are not included. Numeric accounting, models, calibration and firmware are unchanged.

## 0.2.0-dev37

- Hold continuous capture after three consecutive acknowledged freshness rejections, rather than three lifetime rejections. A durably committed capture ends the streak; all failures and the lifetime total remain visible.
- Preserve pending/unknown holds across restarts and context changes. Reject invalid commit bindings before they can replenish the allowance. Never replay a rejected request; recovery uses a later scheduled request at the unchanged minimum cadence.
- Bind this source change to the existing future-only observation context and retain historical consumption and unknown gaps. Models, calibration, firmware freshness checks, and numeric publication gates are unchanged.

## 0.2.0-dev36

- Schedule continuous requests at least one configured interval apart, measured from their actual starts. After a slow completed request, start the next new request without adding an unnecessary whole idle interval; never overlap or replay requests.
- Retain missed nominal-deadline counts and expose each recent overrun with its terminal request identity and elapsed duration. This is a nominal cadence, not a guarantee of exact capture timing.
- Bind the capture implementation into the future-only accounting context. Preserve all earlier frames, contexts, failures and consumption records; clock and flow-bound checks are unchanged.

## 0.2.0-dev35

- Recover on a later scheduled capture after the camera explicitly rejects a stale frame or a clock change. Preserve the failed attempt and hold on unknown outcomes or the third freshness rejection in an accounting context.
- Force a full reading after a rejected frame and start a new consumption segment with an unknown gap. Never estimate usage across that gap.
- Persist capture intent before each continuous request, prevent restart from replaying pending requests, and expose bounded recovery evidence for commissioning.
- Keep existing clock checks, native accounting, models, calibration, and MQTT numeric-value requirements unchanged.

## 0.2.0-dev33

- Replace only the main floating model with a fixed-schedule candidate trained with independent foreground positions on fixed synthetic backgrounds. The secondary model, native preprocessing, floating decoder, calibration and accounting algorithms are unchanged.
- Preserve the model/reader hashes in the pipeline identity. A deployment must bind the new reading-format pipeline while stopped and start a future-only event context; no historical captures or consumption rows are reprocessed.
- Include data-free training-method source and synthetic recipe tests. Original private training inputs, masks and labels are not bundled. Synthetic checks and a limited host diagnostic are development evidence, not a final independent physical-accuracy certificate.

## 0.2.0-dev32

- Decode main floating-point model probabilities without int8 quantization,
  retaining peak order and fractional position. Include the decoder contract
  in pipeline identity; preserve the separate int8 model route.
- Start newly created event-selection contexts at the next capture event.
  Persist that pending floor across restart and keep accounting unchanged until
  the first future event arrives. Existing contexts retain their saved floor,
  terminal results, and pending-request recovery.
- Retain historical rows and link new accounting interpretations with an
  unresolved gap. Legacy FULL mode retains its existing historical processing;
  the future-event behavior applies only to event-selection mode.
- Require decoder, pipeline identity, and future-context regression coverage.
  Keep calibration, models, bounds, capture defaults, and output defaults
  unchanged. These source corrections do not establish physical accuracy.

## 0.2.0-dev31

- Keep cumulative accounting tied to turns established by consecutive valid observations when resolving the original anchor. This avoids re-enumerating already excluded whole-turn possibilities as a tracking session grows.
- Preserve ambiguous gaps and interpretation-change handling; no dial recognition, calibration or output-default change.

# Changes

## 0.2.0-dev30 (local candidate; unpublished)

- Let an accepted, current observation of the final two dials remain eligible
  when cumulative usage has an unbounded upper limit. Keep usage ambiguous and
  withhold its scalar; recent phase motion is never a maximum-flow guarantee.
- Bind eligibility to acquisition, request, cache, accounting segment and
  producer acceptance evidence; rederive active decisions from durable records.
  Keep a genuine initial FULL anchor separately from the latest accepted FULL
  refresh. Missing evidence, wrap uncertainty, gaps and overdue probes use FULL.
- Save per-image masks, bounded decision reasons and timing evidence in trial
  results. Preserve original results and schema1 history without rerunning old
  policy. Do not expose private feedback or eligibility certificates.
- Save accepted-FULL evidence atomically with accounting records. Discard native
  tracker state after failed commits and reconstruct from durable observations.
- Retain default FULL recognition, fixed capture cadence, mandatory alignment,
  models, native algorithms and disabled output defaults. New source fingerprints
  start linked accounting segments with unresolved null gaps in both modes.

## 0.2.0-dev29 (local candidate)

- Add explicit Supervisor FULL-default/EVENT_LAST_TWO recognition options with
  strict shared policy validation and authoritative physical dial mapping.
- Gate partial work on actual masked native support, runtime calibration and
  reuse; keep fixed capture cadence and mandatory alignment/quality checks.
- Force full next-event observations for rejected/inconsistent feedback. Block
  malformed identifiable policy processing without rewriting durable settings.
- Require FULL/restart before selected-context setup/format edits; preserve
  event history, latest-event floors and linked unresolved tracking gaps.
- Show compact effective mode, fallback, advisory cadence and editing guidance,
  with exact context/mask/reasons retained in diagnostics.
- Preserve models, native code, default accounting inputs and output defaults.

## 0.2.0-dev28 (local candidate; not published or deployed)

- Prepare requested runtime-profile dials through an additive native ABI while
  retaining marker alignment and existing crop, visibility and feature guards.
  Clear omitted native and model caches so full reads rebuild omitted rows.
- Copy native output once and omit feature materialization for unobserved rows.
- Preserve full recognition and fixed capture cadence by default; selection
  remains opt-in through the existing development CLI.
- With exact-region reuse disabled, retain full non-reuse preparation before
  applying the model mask. This path claims no omitted-crop savings.
- Add a synthetic native parity check to the container build. Models,
  calibration, accounting and camera firmware are unchanged.

## 0.2.0-dev27

- Add explicit development-only selection of full or last-two-dial recognition,
  with immutable per-capture requests and separate caches for different masks.
- Require durable accounting feedback before the next decision. Missing deadlines,
  changed clocks, restart and uncertain results request a full read. Cadence is a
  recommendation; automatic capture timing and full alignment remain unchanged.
- Preserve unknown upper positions, missing-turn ambiguity, segment history and
  interrupted accounting replay through an additive native mask API.
- Return historical trial results by capture event and selection context, including
  duplicate JPEGs with different masks. Reading results performs no model calls.
- Keep the normal service on full recognition unless an explicit CLI configuration
  is supplied. Invalid selection configuration stops all output and inference workers.
- Model weights, calibration, default options, MQTT dedup behavior and firmware
  remain unchanged. No accuracy, physical cadence or processing-savings claim.

## 0.2.0-dev26 (local candidate; not deployed)

- Suppress equal numeric MQTT readings across new image hashes/timestamps, while
  publishing changed physical interpretation or consumption segment immediately.
- Preserve numeric expiry with fresh-evidence refreshes; unavailable, recovery,
  reconnect and Home Assistant rediscovery still send their required updates.
- Commit dedup state only after all reading messages are acknowledged. Suppressed
  captures remain in local history and do not acquire invented publication timings.
- Keep recognition, physical accounting, calibration, model identities and camera
  behavior unchanged. The two-dial image gate remains a separate local experiment.

## 0.2.0-dev25 (local candidate; not deployed)

- Add read-only per-frame trial results from existing durable inference records.
  Reconnecting after a trial can recover each frame's original pipeline result,
  including rejected/pending results, without new photos or model calls.
- Preserve repeated capture identities while counting distinct images separately.
  Missing or damaged results stay explicit; model estimates remain excluded from
  training and never count as verified accuracy.

## 0.2.0-dev24

- Measure current-session admission-to-recognition waiting, actual consumption work and MQTT acknowledgement attempts separately.
- Correlate at most 64 private capture events in memory to measure app-host capture-request start through all required reading/attribute/availability broker acknowledgements.
- Reject stale, ambiguous and failed publications from successful end-to-end samples; deduplicate acknowledgement samples and do not reconstruct missing timings after restart.
- Preserve stored quantities, physical algorithms and model weights. Changed recognition/consumption source fingerprints require a reviewed relative-segment transition on deployment.
- Broker acknowledgement is not Home Assistant entity receipt, independent accuracy or camera-internal capture timing.

## 0.2.0-dev23 (local candidate; not deployed)

- Add bounded, in-memory monotonic stage durations to the existing diagnostic download.
- Separate normal/reference captures, response headers, JPEG download, storage, recognition and inference commit.
- Keep success, failed operations, rejected estimates and duplicate frame admission separate; no telemetry files or SD writes.
- Preserve model/calibration/number-format logic. The changed recognition source fingerprint starts a separate consumption segment on a later reviewed update; existing records are retained.
- Do not present these stages as end-to-end publication, verified accuracy or camera-internal profiling.

## 0.2.0-dev22 (draft; not deployed)

- Update both container stages to Python 3.14.8 using a verified OCI digest.
- Keep the current eleven-package Linux wheel lock, models and application behavior.
- Refresh dependency and package documentation; Linux build/startup validation is required for this draft.

## 0.2.0-dev21 (draft; not deployed)

- Add a short capture trial to Captures, with progress, unique/repeated image counts and Stop. It makes at most three acquisition attempts without enabling automatic capture or changing options.
- Keep the request ID across page reloads. Resolve lost replies through status checks; an explicit retry reuses the same ID rather than starting another trial.
- Preserve verified images when cancelling or rejecting capture timing. Interrupted trials stay stopped after an app restart.
- Reject damaged trial records without replacing them, and keep the rest of the website available. Models, calibration and number format are unchanged from dev20.
- Check the active reader before the first image; pending recognition no longer falsely changes trial identity.
- Document trial limits and correct stale Linux packaging notes.

## 0.2.0-dev20 (draft; not deployed)

- Use the existing floating-point main-dial model to avoid large jumps seen in saved-image tone tests. The secondary model is unchanged.
- Validate the separate model input/output contracts while preserving native alignment, needle pivots and rejection checks.
- Keep old model results and reviews in history. A model change requires saving the number format against the new reader before current readings or consumption resume.
- Begin a separate consumption segment after the format is rebound; do not silently carry an old model's consumption anchor forward.


## 0.2.0-dev19 (local candidate)

- Keep the unchecked camera status readable in the compact Auto layout.
- Explain image-control availability in Settings and link to the camera website when needed.
- Label MQTT output correctly and show Off when publication is disabled.
- Load the notification script once.

## 0.2.0-dev18 (local candidate)

- Keep connection failures on the visible form instead of stacking global and setup errors.
- Cancel pending capture reviews when leaving for setup; preserve unsaved review and configuration drafts.
- Retain typed dial names and valid coordinates immediately, including when switching editor modes before blur.
- Show missing revolution values inline and focus the field without a browser validation popup.
- Keep failed loads from advancing setup and show unavailable MQTT status after an app outage.
- Keep browser route fragments separate from page IDs so navigation opens at the top without anchor jumps.

## 0.2.0-dev17 (local candidate)

- Start setup with gas, water or electric meter type and supported units.
- Keep existing readings in their saved units until an explicit new number format is applied. A unit change requires entering each dial value again.
- Store meter choices independently of images and calibration; preserve invalid files before replacement and reject stale saves.
- Keep the first step compact on mobile and desktop, with one error and a reload action after a failed request.

## 0.2.0-dev16 (local candidate)

- Keep the manual-review photo visible while scrolling phone dial inputs.
- Widen position fields so the Unknown placeholder fits on narrow screens.
- Preserve the dev15 recognition, framing and persistence behavior.

## 0.2.0-dev15 (local candidate)

- Add immediate crop, rotation and straightening, saved with Next.
- Keep original images and source calibration unchanged by framing.
- Use the framing map for alignment, dial placement and number-format previews.
- Keep crop handles anchored, enlarge touch targets and follow rotated resize cursors.
- Fit the desktop editor in one pane and keep mobile toolbars within the screen.

## 0.2.0-dev14 (local candidate)

- Auto chooses light intensity and exposure with gain held at zero, using at most eight temporary pictures. Keep the camera model visible and collapse manual controls. The preference survives app restart independently of the sensor's exposure/gain switches.
- Require the camera's temporary-capture contract. Check request, image, time, orientation and restoration receipts; never fall back to older capture APIs. Block captures after an uncertain operation, including across app restart, until saved settings are explicitly reactivated and verified.
- Save the selected light/exposure pair once, activate both without restarting, and take a normal reference picture. Reject an unusable final picture while keeping the current reference. After a flip, require a new reference and saved calibration before scheduled capture.
- Keep original trial JPEGs and their hashes in a bounded separate archive. Trials never enter readings or training. Picture statistics describe image quality, not recognition accuracy or measured sensor noise.
- Show progress inside the image and offer a saved-settings reload after failures. Camera startup recovery and physical light/sensor behavior remain unverified; this candidate is undeployed.

## 0.2.0-dev13 (local candidate)

- Add saved exposure, gain and flip controls to Image when the camera advertises the matching activation contract. Keep the camera model visible; automatic exposure/gain mode hides manual controls and brightness.
- Keep edits local until an explicit picture or activation request. Apply lighting and image choices in order, carry only verified matching revisions between them, and preserve drafts during repeated status polls. Unchanged choices do not write to SD.
- Persist uncertain activation and block captures across restart. Require a verified orientation receipt, new reference and saved calibration after a flip before scheduled capture can resume. Preview flips immediately relative to a proven camera picture; do not guess the orientation of uploaded images.
- Keep a stale picture dimmed with one centered capture button. Capture masking stays inside the image. Use compact controls with accessible names and a pinned image on mobile.
- Shorten temporary reference filenames so valid Windows data paths do not fail at the ordinary filename-length limit.
- Models, native reading/accounting libraries and saved calculation assumptions are unchanged. This candidate is undeployed; matching camera firmware and physical behavior require separate validation and approval. Automatic exposure/gain is not automatic lighting calibration.

## 0.2.0-dev12 (review candidate)

- Add optional original-image archives to SMB/NFS shares mounted by Home Assistant under /media. Keep local app storage as the default and preserve all local images.
- Run NAS filesystem work in a separate, bounded process. Keep a durable capture-event cursor, verify file/hash readback, reuse interrupted staging files and retain duplicate acquisition events without duplicating JPEG objects.
- Preserve capture timestamps and monotonic-clock provenance. Exclude credentials, model estimates and labels; do not admit archive images to training or count them as verified accuracy.
- Add compact Data controls, copy counts, readable failures and explicit retries. Save through Next with optimistic revision checks; status polling retains unsaved edits and validation errors.
- Keep the current setup tab visible when switching screen sizes. Drain small rejected POST bodies briefly so an access rejection does not appear as a connection reset.
- Request the media directory mapping for the app. Do not add Supervisor administration privileges, SMB credentials, an external receiver or new dependencies.
- Models, recognition, physical calculations and camera configuration are unchanged. Real SMB/NFS operation remains unverified; this candidate is not deployed.

## 0.2.0-dev11 (review candidate)

- Add a separate Lighting step with explicit camera-settings loading, built-in or addressable lighting, GPIO, pixel format/count, dedicated white, RGB and custom channel mix. Brightness belongs on Image and scales the selected light.
- Use the installed camera's existing conflict-protected save and lighting-activation handlers. Preserve unrelated configuration bytes; unchanged choices cause no SD write. Lighting applies without restarting the camera.
- Persist uncertain write/activation state and block new captures until saved choices are loaded and explicitly activated. Do not retry uncertain writes automatically. Camera credentials and raw configuration are not sent to the browser or stored in the intent record.
- Gray a stale photo and highlight its centered Take picture button; retain an unchanged reference. Keep camera model visible and custom RGBW mix free of the RGB picker. Hide the mobile step-strip scrollbar without causing page overflow.
- Preserve models, native cores, calculations, calibration, number format and application options. Exposure, gain and sensor orientation still use the camera website. Physical lighting behavior has not been verified by this candidate.

## 0.2.0-dev10 (review candidate)

- Add a compact guided setup: Image, Alignment, Dials, Number format, Data and Finish. Next validates and applies the relevant step; finishing does not restart the camera or enable capture/MQTT.
- Separate the three alignment markers from dial editing. Keep all dials in one selector with X/Y controls, proportion locking, rim landmarks and a separate needle pivot.
- Keep the reference beside controls on desktop and visible while scrolling controls on mobile. Add grid, zoom and fit icons without altering image pixels.
- Reuse an unchanged reference and calibration. A different reference requires fresh geometry. Failed image loads retain the old reference.
- Add explicit, asynchronous camera checks and setup photos. Page navigation never probes or captures from the camera. Verified photos become reference candidates, not reading events or training labels.
- Add Settings for camera status, local HA storage and diagnostics. Camera setting controls remained on the camera website in this version; dev11 integrates the existing lighting handlers.
- Fix stale navigation, legacy calibration bookmarks and selection resets. Use one specific setup error instead of duplicate notifications.
- Preserve trained models, native cores, physical calculation, saved reader assumptions and application options.


## 0.2.0-dev9 (review candidate)

- Remove position-error controls from Number format, including Advanced. Editing
  physical dial values preserves saved reader assumptions. New formats retain
  the provisional ÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã¢â‚¬Â ÃƒÂ¢Ã¢â€šÂ¬Ã¢â€žÂ¢ÃƒÆ’Ã†â€™Ãƒâ€šÃ‚Â¢ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â€šÂ¬Ã…Â¡Ãƒâ€šÃ‚Â¬ÃƒÆ’Ã¢â‚¬Â¦Ãƒâ€šÃ‚Â¡ÃƒÆ’Ã†â€™Ãƒâ€ Ã¢â‚¬â„¢ÃƒÆ’Ã‚Â¢ÃƒÂ¢Ã¢â‚¬Å¡Ã‚Â¬Ãƒâ€¦Ã‚Â¡ÃƒÆ’Ã†â€™ÃƒÂ¢Ã¢â€šÂ¬Ã…Â¡ÃƒÆ’Ã¢â‚¬Å¡Ãƒâ€šÃ‚Â±0.1 default until model/calibration error is validated; this
  is not a claim of measured model accuracy or a user-adjustable accuracy setting.
- Use full-resolution dial sampling in the server app. Sparse sampling remains
  available for diagnostics with a distinct pipeline identity. Four saved frames
  retained feasible ranges with full sampling; sparse sampling rejected one.
  This does not verify their reading accuracy. The trained models stay unchanged.
- Reject a reader result whose sampling/pipeline identity differs from the active
  reader instead of relabeling it as the current pipeline.
- Check passive camera readiness before each scheduled capture and distinguish
  missing hardware, unavailable settings, unsynchronized clocks and busy cameras.
- Show feasible total ranges and the register digits shared by every current
  range. Inconsistent estimates identify a conflicting dial group without
  guessing which individual dial is wrong or publishing a replacement total.
- Reconcile absolute offsets with existing cumulative-consumption bounds and
  replay the decisions after restart. Unbounded intervals retain possible whole
  turns. Changed interpretation starts a separate segment and retains old records.
- Current source and format identities gate status and optional MQTT output;
  pending or rejected captures cannot publish an earlier temporal estimate.
- Preserve reference, calibration, model and native-core contracts. This candidate
  does not flash the camera, change its settings or enable capture or MQTT.

## 0.2.0-dev8

- Handle stop requests during initialization and drain active requests and
  workers within a shared 35-second deadline. Supervisor stop grace is 45 seconds.
- Emit bounded readiness and shutdown events. A timed-out stop remains a failure.
- Recognition models, calibration, physical calculations and native cores remain
  unchanged. The approved three-image trial and two clean stops were verified.

## 0.2.0-dev7

- Linux camera connections request smaller TCP segments before connecting,
  reducing the impact of large-packet loss without changing the camera or LAN.
- Connection attempts share the remaining capture deadline. IPv4, IPv6, TLS
  verification and platforms without this socket option retain their behavior.
- Image hashes, capture identity checks and the total capture deadline stay
  enforced. Failed or partial transfers remain rejected, with no capture retry.
- Models, reference images, calibration, number format and capture/MQTT settings
  are unchanged. This update does not flash or restart the camera.

## 0.2.0-dev6

- Camera transfers use the complete 20-second capture deadline. A separate
  five-second idle timeout no longer cuts off an otherwise valid response.
- Connection setup stays bounded to five seconds; redirects, malformed images
  and capture metadata checks retain their existing behavior.
- Capture, MQTT, calibration, number formatting and saved images are preserved.
  This update does not change camera firmware or start automatic capture.

## 0.2.0-dev5

- Unchanged dial regions can reuse preprocessing and model output after alignment.
  Changed pixels or alignment use the full processing path.
- Rejected frames and model failures clear the affected reusable results.
- This changes the recognition pipeline identity. Review and save Number format
  for the new pipeline before enabling capture or MQTT.
- Archived-image parity tests pass. The nine different test photographs needed
  full processing, so no live-camera speedup is established.

## 0.2.0-dev4

- Larger phone and tablet touch targets, input text and crop handles.
- Clearer Home Assistant installation and test status.

## 0.2.0-dev3

- Home Assistant app repository metadata and branch-specific installation guide.


