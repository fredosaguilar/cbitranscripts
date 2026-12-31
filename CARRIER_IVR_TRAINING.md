# Carrier Connect v2 — supervised IVR routing

* Isolated draft; do not merge to master, enable the live flag, replace a Retell production agent or alter n8n.
* WA Progressive policy numbers: preserve the number in AgencyZoom; only the outbound IVR input omits the dash and suffix. Leading zeroes remain strings. For a dashed Progressive number, confirm the policy issuing state if the normalized read-only API has no state; do not infer from mailing state or agency location. No formatting change for other states/carriers.
* Never commit real policy numbers, customer IDs, caller transcripts, recordings, access tokens, or credential values.

## Verified route inventory (2026-12-30)
| Destination | Official purpose | IVR mapping |
| --- | --- | --- |
| +1 877 776 2436 | Agency-dedicated service | Unmapped. Earlier test produced a transfer event; later test ended with agent hangup. No retained menu evidence. A 2019 Progressive Commercial guide lists option 2 for agency services; this is a historical candidate, not a live-verified step. |
| +1 800 444 4487 | Commercial policy service | Candidate only; do not automatically switch agency calls. |

Historical candidate: [Progressive Commercial guide, revised November 6, 2019, p. 3 (third-party hosted)](https://myglobalfirst.com/wp-content/uploads/2024/02/Progressive-Commercial.pdf#page=3). It also lists option 3 for agency supplies, which is not the desired servicing route. Do not pre-send either digit.

Official sources: [Agency-dedicated help](https://www.foragentsonlylogin.progressive.com/registration/verifyinfo/registrationhelp/), [Commercial service](https://www.progressivecommercial.com/about-us/customer-service/).

## Capture actual menu evidence
1. Arrange one supervised menu-only call on the verified agency line. No real customer, policy, PIN, login, or tax identifier is needed just to hear the opening prompts.
2. Listen to IVR prompts; log the exact short menu phrase and the corresponding single digit only. End the mapping call at the policy/credential prompt or live person; never fabricate account details. Do not record a live person or private data.
3. Repeat when authorized, verify the same prompt/choice sequence, and review both observations. Store only sanitized public menu phrases. Run carrier_ivr.review_observations(first, second, reviewed_on=..., reviewer_confirmed=True); apply its output to ROUTE_MAP in a reviewed commit. This requires human approval and does not activate any route.
4. Use the reviewed path only after each corresponding audible menu prompt has been recognized. If a prompt differs or the map is over 30 days old, use the normal listening fallback. No blind keypad sequences or retries.
5. Run synthetic simulations of correct menu, changed menu, unexpected credential request, repetitive menu, hold music, live transfer, and disconnected/closed line. Then test one authorized live call in staging; compare cost per *reported transfer*, and have the employee confirm that the representative actually connected.

## Retell V2 staging agent
Copy the existing agent into a separate version or agent. Keep original unchanged. The current agent does not consume ivr_route_instructions; add the draft instructions in CARRIER_IVR_AGENT_V2.md before testing the candidate. Configure the Press Digit and warm transfer tools, no client data retention, a finite call budget and no automatic re-dial. Do not change the existing phone number assignment or production environment. Explicitly set an override agent in the isolated pilot when authorized. Current route has no hard-coded menu choices. Do not claim measured savings until benchmarked.

## Tests
Run `python -m unittest discover -s . -p 'test_carrier_ivr.py'` in the repository root. All samples are synthetic; the live API is mocked.
