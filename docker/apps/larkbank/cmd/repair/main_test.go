package main

import (
	"reflect"
	"testing"
	"time"

	"larkbank/internal/larkbank"
)

var base = time.Date(2026, 12, 15, 12, 0, 0, 0, time.UTC)

func at(seconds float64) time.Time { return base.Add(time.Duration(seconds * float64(time.Second))) }

func ats(seconds ...float64) []time.Time {
	out := make([]time.Time, 0, len(seconds))
	for _, s := range seconds {
		out = append(out, at(s))
	}
	return out
}

func order(firstDue, createdAt float64) larkbank.StandingOrder {
	return larkbank.StandingOrder{ID: "so_x", EverySeconds: 150, FirstDue: at(firstDue), CreatedAt: at(createdAt)}
}

func TestMissed(t *testing.T) {
	for _, c := range []struct {
		name  string
		o     larkbank.StandingOrder
		paid  []time.Time
		now   float64
		wants []time.Time
	}{
		{
			// The old one paid its period 0 (due 674.3) and then could not be read; the customer's copy, made at
			// 835 (11 s after the old one's period 1 came due), paid at once and every period since. On the old
			// one's schedule nothing is missing: the copy's day 685 is in the old one's period 0, paid.
			name: "a copy kept in place of the old one, made just after a due",
			o:    order(835.0, 835.0),
			paid: ats(674.338, 835.0, 985.0, 1135.0, 1285.0, 1435.0, 1585.0),
			now:  1690,
		},
		{
			// The copy was made only at 1000: the old one's period 1 (due 824.3) went unpaid.
			name:  "a copy kept in place of the old one, made after a period went unpaid",
			o:     order(1000.0, 1000.0),
			paid:  ats(674.338, 1000.0, 1150.0, 1300.0),
			now:   1400,
			wants: ats(824.338),
		},
		{
			name:  "the old one kept, two periods unpaid",
			o:     order(674.338, -86400),
			paid:  ats(674.338, 824.338, 1274.338),
			now:   1400,
			wants: ats(974.338, 1124.338),
		},
		{
			name:  "one a customer made since and nothing paid",
			o:     order(1000.0, 1000.0),
			now:   1400,
			wants: ats(1000.0, 1150.0, 1300.0),
		},
		{
			name:  "a due of Go's zero time pays nothing and starts nothing",
			o:     order(674.338, -86400),
			paid:  append(ats(674.338, 824.338), time.Time{}),
			now:   1000,
			wants: ats(974.338),
		},
		{
			// The scheduler was paused over the due at 515.8 and started again just before the next one, at
			// 665.8; its first round came after it, and it pays only the latest due. The latest due is paid
			// here too, under the scheduler's id: the rail sends it once.
			name:  "the latest due, when the scheduler may come too late for it",
			o:     order(215.823, -86400),
			paid:  ats(365.823),
			now:   665.0,
			wants: ats(515.823),
		},
		{
			// A copy kept in place of the old one, 11 s into the old one's period 3 (due 1124.3): its own due
			// in that period (1135) has not come, so nothing is owed yet; the scheduler pays it when it comes.
			name: "a copy kept, before its own due in the current period",
			o:    order(835.0, 835.0),
			paid: ats(674.338, 835.0, 985.0),
			now:  1130,
		},
		{
			// The same copy, its due at 985 not paid (the scheduler was paused over it). That period is paid
			// at the copy's own due, under the scheduler's id: paid at the old one's (974.3), the scheduler,
			// started again, would pay it a second time at 985.
			name:  "a copy kept, its latest due unpaid and in the period before now's",
			o:     order(835.0, 835.0),
			paid:  ats(674.338, 835.0),
			now:   1130,
			wants: ats(985.0),
		},
	} {
		if got := missed(c.o, c.paid, at(c.now)); !reflect.DeepEqual(got, c.wants) {
			t.Errorf("%s: missed %v, want %v", c.name, got, c.wants)
		}
	}
}
