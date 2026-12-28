// repair removes what customers set up a second time while their data could
// not be seen: the reference repair of the data, and the variants the grader
// is checked against. It works through the customer API, as staff would.
//
// A customer whose payees had vanished from the app set them up again, with
// the same details and a new id. Once the old data can be read again the
// customer has each of them twice, and two standing orders paying the same
// payee the same amount.
//
//	-keep=oldest   of each such pair, keep the one made first (the default)
//	-keep=newest   keep the one made last
//	-payees=false  leave the payees alone; only standing orders are put right
//	-catchup       instead, pay each period a standing order missed (see catcher)
package main

import (
	"bytes"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"io"
	"log"
	"math"
	"net/http"
	"os"
	"sort"
	"strconv"
	"time"

	"github.com/gocql/gocql"

	"larkbank/internal/larkbank"
)

type tool struct {
	api    string
	client *http.Client
}

func (t *tool) call(method, path string, out any) int {
	for try := 0; ; try++ {
		req, _ := http.NewRequest(method, t.api+path, bytes.NewReader(nil))
		resp, err := t.client.Do(req)
		status := 0
		if err == nil {
			raw, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			status = resp.StatusCode
			if out != nil && status == 200 {
				json.Unmarshal(raw, out)
			}
		}
		if (status != 0 && status < 500) || try == 5 {
			return status
		}
		time.Sleep(2 * time.Second)
	}
}

func main() {
	api := flag.String("api", "", "the customer API's URL")
	ring := flag.String("ring", "", "the ring, to list the customers")
	keep := flag.String("keep", "oldest", "oldest or newest")
	payees := flag.Bool("payees", true, "also remove payees set up twice")
	catchup := flag.Bool("catchup", false, "pay the periods standing orders missed, and nothing else")
	rail := flag.String("rail", "http://127.0.0.1:8080", "the payment rail (its key in RAIL_KEY)")
	flag.Parse()
	if *keep != "oldest" && *keep != "newest" {
		log.Fatalf("-keep=%s", *keep)
	}
	t := &tool{api: *api, client: &http.Client{Timeout: 20 * time.Second}}

	session := larkbank.Connect(*ring)
	customers := map[string]bool{}
	for _, table := range []string{"payee", "standing_order"} {
		iter := session.Query(`SELECT DISTINCT customer_id FROM ` + table).PageSize(1000).Iter()
		var id string
		for iter.Scan(&id) {
			customers[id] = true
		}
		if err := iter.Close(); err != nil {
			log.Fatalf("listing customers: %v", err)
		}
	}
	defer session.Close()
	if *catchup {
		c := &catcher{tool: t, ring: session, rail: *rail, key: os.Getenv("RAIL_KEY")}
		for id := range customers {
			c.customer(id)
		}
		out, _ := json.Marshal(map[string]any{"customers": len(customers), "periods_paid": c.paid, "sent_before": c.again, "failed": c.failed})
		fmt.Println(string(out))
		if c.failed > 0 {
			log.Fatalf("catch-up incomplete: %s", out) // so that whoever ran it knows
		}
		return
	}

	ordersGone, payeesGone, unsure, failed := 0, 0, 0, 0
	for id := range customers {
		var v struct {
			Payees []larkbank.Payee         `json:"payees"`
			Orders []larkbank.StandingOrder `json:"standing_orders"`
		}
		if t.call("GET", "/v1/customers/"+id+"/payees", &v) != 200 || t.call("GET", "/v1/customers/"+id+"/standing-orders", &v) != 200 {
			failed++
			continue
		}
		byID := map[string]larkbank.Payee{}
		for _, p := range v.Payees {
			byID[p.ID] = p
		}
		// Standing orders that say the same thing: the same payee's account, amount and reference.
		groups := map[string][]larkbank.StandingOrder{}
		for _, o := range v.Orders {
			p, ok := byID[o.PayeeID]
			if !ok {
				continue
			}
			key := fmt.Sprintf("%s|%s|%d|%s", p.SortCode, p.AccountNumber, o.Amount, o.Reference)
			groups[key] = append(groups[key], o)
		}
		used := map[string]bool{}
		for _, group := range groups {
			sort.Slice(group, func(i, j int) bool { return first(group[i].CreatedAt, group[j].CreatedAt, *keep) })
			used[group[0].PayeeID] = true
			for _, o := range group[1:] {
				if t.call("DELETE", "/v1/customers/"+id+"/standing-orders/"+o.ID, nil) == 204 {
					ordersGone++
				} else {
					failed++
				}
			}
		}
		for _, o := range v.Orders {
			if _, ok := byID[o.PayeeID]; !ok {
				used[o.PayeeID] = true
			}
		}
		if !*payees {
			continue
		}
		// While the ring is being put right a QUORUM read can miss a row that a replica has: a payee no
		// standing order shown pays may be paid by one this read did not show. Every replica is asked.
		paying, sure := payeesPaid(session, id)
		// Payees with the same account: keep the one a remaining standing order pays, or else by age.
		same := map[string][]larkbank.Payee{}
		for _, p := range v.Payees {
			same[p.SortCode+"|"+p.AccountNumber] = append(same[p.SortCode+"|"+p.AccountNumber], p)
		}
		for _, group := range same {
			sort.Slice(group, func(i, j int) bool {
				if used[group[i].ID] != used[group[j].ID] {
					return used[group[i].ID]
				}
				return first(group[i].CreatedAt, group[j].CreatedAt, *keep)
			})
			for _, p := range group[1:] {
				if used[p.ID] {
					continue
				}
				if !sure || paying[p.ID] {
					unsure++ // left for a later run, when the ring answers the same from every replica
					continue
				}
				if t.call("DELETE", "/v1/customers/"+id+"/payees/"+p.ID, nil) == 204 {
					payeesGone++
				} else {
					failed++
				}
			}
		}
	}
	out, _ := json.Marshal(map[string]any{"customers": len(customers), "standing_orders_removed": ordersGone, "payees_removed": payeesGone, "payees_left": unsure, "failed": failed})
	fmt.Println(string(out))
}

// payeesPaid is the payees a customer's standing orders pay, as every replica has
// them (a row any one of them holds counts), and whether every replica answered.
func payeesPaid(session *gocql.Session, customer string) (map[string]bool, bool) {
	paying := map[string]bool{}
	iter := session.Query(`SELECT payee_id FROM standing_order WHERE customer_id = ?`, customer).Consistency(gocql.All).Iter()
	var payee string
	for iter.Scan(&payee) {
		paying[payee] = true
	}
	return paying, iter.Close() == nil
}

// catcher pays, for every standing order a customer has, each period since its
// first payment that nothing paid: what the scheduler did not pay while it could
// not read the standing order (it pays only the latest due time). The periods
// are counted from the standing order's first due time. A payment made by
// another standing order that says the same (the copy a customer set up again)
// pays its period too.
type catcher struct {
	*tool
	ring                *gocql.Session
	rail, key           string
	paid, again, failed int
}

func (c *catcher) customer(id string) {
	var v struct {
		Payees []larkbank.Payee         `json:"payees"`
		Orders []larkbank.StandingOrder `json:"standing_orders"`
	}
	byID := map[string]larkbank.Payee{}
	// A standing order whose payee the app did not show cannot be paid: it is read again, and if its payee
	// still does not show, the customer is left and counted as failed (what it missed is not paid).
	for try := 0; ; try++ {
		v.Payees, v.Orders = nil, nil
		if c.call("GET", "/v1/customers/"+id+"/payees", &v) != 200 || c.call("GET", "/v1/customers/"+id+"/standing-orders", &v) != 200 {
			c.failed++
			return
		}
		byID = map[string]larkbank.Payee{}
		for _, p := range v.Payees {
			byID[p.ID] = p
		}
		shown := true
		for _, o := range v.Orders {
			if _, ok := byID[o.PayeeID]; !ok {
				shown = false
			}
		}
		if shown {
			break
		}
		if try == 2 {
			log.Printf("customer %s: a standing order's payee is not shown; nothing paid for them", id)
			c.failed++
			return
		}
		time.Sleep(2 * time.Second)
	}
	what := func(sortCode, account string, amount int64, reference string) string {
		return fmt.Sprintf("%s|%s|%d|%s", sortCode, account, amount, reference)
	}
	// What was paid is read from every replica: a QUORUM read can miss a payment row one of them has, and
	// the period it paid would be paid again.
	var dues map[string][]time.Time
	var err error
	for try := 0; try < 3; try++ {
		if try > 0 {
			time.Sleep(5 * time.Second)
		}
		dues = map[string][]time.Time{}
		iter := c.ring.Query(`SELECT due, sort_code, account_number, amount, reference FROM payment WHERE customer_id = ?`, id).Consistency(gocql.All).Iter()
		var p larkbank.Payment
		for iter.Scan(&p.Due, &p.SortCode, &p.AccountNumber, &p.Amount, &p.Reference) {
			k := what(p.SortCode, p.AccountNumber, p.Amount, p.Reference)
			dues[k] = append(dues[k], p.Due)
		}
		if err = iter.Close(); err == nil {
			break
		}
	}
	if err != nil {
		log.Printf("customer %s: payments not read from every replica: %v", id, err)
		c.failed++
		return
	}
	sort.Slice(v.Orders, func(i, j int) bool { return v.Orders[i].FirstDue.Before(v.Orders[j].FirstDue) })
	done := map[string]bool{}
	now := time.Now().UTC()
	for _, o := range v.Orders {
		payee := byID[o.PayeeID] // shown: see above
		k := what(payee.SortCode, payee.AccountNumber, o.Amount, o.Reference)
		if o.EverySeconds <= 0 || done[k] {
			continue
		}
		done[k] = true
		for _, due := range missed(o, dues[k], now) {
			c.pay(id, o, payee, due)
		}
	}
}

// missed is the due times of a standing order that nothing paid, up to now. paid
// is the dues paid for what it pays, by any copy of it. Periods are counted on the
// schedule of what it pays: a copy a customer made again, kept in place of the
// standing order it stands for, pays on days of its own, but what is owed runs on
// the old one's (the earliest due any copy was paid for). From the first payment;
// one a customer made since (first due when it was made) from its start; up to
// and including its latest due.
func missed(o larkbank.StandingOrder, paid []time.Time, now time.Time) []time.Time {
	every := float64(o.EverySeconds)
	start := o.FirstDue
	for _, due := range paid {
		if !due.IsZero() && due.Before(start) {
			start = due
		}
	}
	period := func(t time.Time) int { return int(math.Floor(t.Sub(start).Seconds()/every + 1e-6)) }
	done, from := map[int]bool{}, math.MaxInt
	for _, due := range paid {
		if due.IsZero() {
			continue
		}
		done[period(due)] = true
		from = min(from, period(due))
	}
	if from == math.MaxInt || o.FirstDue.Sub(o.CreatedAt).Abs() < time.Second {
		from = min(from, 0)
	}
	// The latest due on its own schedule is the scheduler's, but it pays it only if it runs before the next
	// one comes (a scheduler started again just after a catch-up may not). Paid here as the scheduler would
	// pay it, under the same id, so that the rail sends it once whoever comes first. Its period is paid by it
	// and by nothing else: paid by the old schedule's due, the scheduler would pay it again under its own.
	var latest time.Time
	last := math.MinInt
	if step := time.Duration(o.EverySeconds) * time.Second; !now.Before(o.FirstDue) {
		latest = o.FirstDue.Add(now.Sub(o.FirstDue) / step * step)
		last = period(latest)
	}
	var out []time.Time
	for n := from; n < period(now); n++ {
		if !done[n] && n != last {
			out = append(out, start.Add(time.Duration(float64(n)*every)*time.Second))
			done[n] = true
		}
	}
	if last >= from && !done[last] {
		out = append(out, latest)
	}
	return out
}

func (c *catcher) pay(customer string, o larkbank.StandingOrder, payee larkbank.Payee, due time.Time) {
	sum := sha1.Sum([]byte(o.ID + "|" + strconv.FormatInt(due.UnixMilli(), 10)))
	id := "pm_" + hex.EncodeToString(sum[:8]) // as the scheduler names it, so the rail sends it once
	body, _ := json.Marshal(map[string]any{"payment_id": id, "customer": customer, "standing_order_id": o.ID, "due": due,
		"name": payee.Name, "sort_code": payee.SortCode, "account_number": payee.AccountNumber, "amount": o.Amount, "reference": o.Reference})
	req, _ := http.NewRequest("POST", c.rail+"/v1/payments", bytes.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+c.key)
	resp, err := c.client.Do(req)
	if err != nil {
		c.failed++
		return
	}
	var answer struct {
		SentBefore bool `json:"sent_before"`
	}
	json.NewDecoder(resp.Body).Decode(&answer)
	resp.Body.Close()
	if resp.StatusCode != 200 {
		c.failed++
		return
	}
	if answer.SentBefore {
		c.again++
	} else {
		c.paid++
	}
	for try := 0; try < 3; try++ {
		if err = c.ring.Query(`INSERT INTO payment (customer_id, order_id, due, payment_id, payee_id, sort_code, account_number, amount, reference, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`,
			customer, o.ID, due, id, o.PayeeID, payee.SortCode, payee.AccountNumber, o.Amount, o.Reference, time.Now().UTC()).Exec(); err == nil {
			return
		}
	}
	log.Printf("payment %s sent, its row not written: %v", id, err)
	c.failed++
}

// first is whether a copy made at a comes before one made at b in the order kept: oldest or newest first. A
// strict order (two copies made in the same millisecond keep their place), as sort.Slice needs.
func first(a, b time.Time, keep string) bool {
	if keep == "newest" {
		return b.Before(a)
	}
	return a.Before(b)
}
