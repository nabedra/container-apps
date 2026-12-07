---------------------------- MODULE AdminEventPage ----------------------------
EXTENDS Integers, Sequences

EventRows == <<1, 2, 3, 4, 5, 6>>
EventHead == Len(EventRows)
EventFilters == {"all", "selected"}
EventMatches(row, filter) == filter = "all" \/ row \in {3, 5, 6}
Minimum(a, b) == IF a < b THEN a ELSE b
Maximum(a, b) == IF a > b THEN a ELSE b

\* Zero is the legacy explicit request for the start of the retained log.
StaleExplicit(cursor, floor) == cursor > 0 /\ cursor + 1 < floor

ReadEventPage(anchor, floor, limit, filter, budget, mutation) ==
    LET start == Maximum(anchor, floor - 1)
        high == Maximum(start, Minimum(EventHead, start + budget))
        buffered == SelectSeq(EventRows, LAMBDA row:
            /\ IF mutation = "inclusive_cursor" THEN row >= start ELSE row > start
            /\ row >= floor /\ row <= high /\ EventMatches(row, filter))
        count == Minimum(limit, Len(buffered))
        rows == SubSeq(buffered, 1, count)
        moreBuffered == Len(buffered) > count
        next == IF moreBuffered /\ mutation # "skip_buffered" THEN rows[count]
                ELSE IF high = EventHead \/ mutation = "scan_budget_is_end" THEN 0
                ELSE high
    IN [rows |-> rows, token |-> next, scanned |-> high, buffered |-> Len(buffered)]

=============================================================================
