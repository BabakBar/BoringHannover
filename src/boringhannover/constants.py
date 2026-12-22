from zoneinfo import ZoneInfo


BERLIN_TZ = ZoneInfo("Europe/Berlin")

# How far into the future we include events in the output (movies and concerts).
# Unified 2-week window keeps the UI focused and prevents overwhelming users.
EVENT_LOOKAHEAD_DAYS = 14

# City Occasions need more lead time for planning festivals and seasonal visits.
OCCASION_LOOKAHEAD_DAYS = 30

# End is inclusive; retain useful detail pages for the next seven Berlin dates.
OCCASION_RETENTION_DAYS = 7

# The publication reader refuses more occasions than this, which bounds its
# GitHub requests. Measured with 100 markets that each list 30 dates: 0.5 MiB of
# the 1 MiB file budget and 1.0 of the 8 MiB total, so the count binds first.
# Raise it only with new measurements.
MAX_OCCASIONS = 100
