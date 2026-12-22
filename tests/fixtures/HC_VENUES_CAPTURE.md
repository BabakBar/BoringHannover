# Capitol Hannover and Swiss Life Hall listing fixtures

`capitol_listing.html` and `swiss_life_hall_listing.html` each keep three
`a.hc-card-link-wrapper` cards and their container from
https://www.capitol-hannover.de/events/ and https://www.swisslife-hall.de/events/
(captured 22 Dec 2026). The cards are as captured, except that the `<source>`
elements of each `<picture>` and blank lines are removed.

| Venue | Card | Why |
|---|---|---|
| Capitol | Forever Young – Das Original | Plain card. |
| Capitol | The Jetlags | Several dates: the visible date starts with "AB". |
| Capitol | LaFee | Labelled "Ausverkauft". |
| Swiss Life Hall | Özcan Cosar | Several dates. |
| Swiss Life Hall | Der Nussknacker | Starts at 19:30. |
| Swiss Life Hall | Riverdance | Plain card. |

The visible date has no time. The `datetime` attribute has one, and on the capture
date it equalled "Beginn" on the event's own page for all 20 listed shows.
