# Proof of work for the forecast server

**Status: proposed. Not built, and nothing needs it yet.**

## Goal

Keep bulk scrapers from swamping a small server, without accounts, cookies, CAPTCHAs, fingerprinting or keeping anyone's address. A caller does a little
math for each request. One person never notices; someone making a hundred thousand requests does.

## How it works

**1. Get a nonce.** One small request, good for about a minute:

```
GET /v2/pow
{"nonce": "1.1798034521.12.q8Zr3kXw9aTf.5b0c...", "bits": 12, "free": 20, "expires": 1798034521, "now": 1798034461}
```

`bits` is the current difficulty. The nonce holds its own expiry and difficulty and is signed by the server, so the server doesn't have to store it and
nobody can make one up or prepare answers ahead of time.

**2. Solve each request.** Find a `counter` so that this hash starts with at least `bits` zero bits:

```
SHA-256( nonce + "\n" + timestamp + "\n" + request + "\n" + counter )
```

`timestamp` is in seconds. `request` is the path and parameters in one standard form, so an answer for one request is no good for another:

- **Positions rounded to 0.1°, with one decimal place.** 40.001 and 40.0 are the same request with the same hash, so nudging the position doesn't get around the
  limits below. The server already rounds every position this way. Clients should round before sending too: then a finer position never leaves the device, and there's no doubt about which way
  a value halfway between rounds.
- The radius in whole nautical miles, rounded up. Lists of aircraft sorted.
- Parameters in alphabetical order, leaving out any at their default, and without `pow`.

For example: `/v2/point/40.7/-73.9/25?path=1`.

**3. Send it,** with the answer as the last parameter:

```
GET /v2/point/40.7/-73.9/25?path=1&pow={nonce},{timestamp},{counter}
```

It's a parameter rather than a header because browsers send an extra request before any cross-site request with a custom header.

**The server checks, cheapest first:**

1. The nonce's signature is right and it hasn't expired.
2. The timestamp is within a minute of now. (Use `now` from step 1 to correct a clock that's off.)
3. The hash has enough zero bits.
4. The hash hasn't been used. Used hashes are kept until the nonce expires, then dropped. Repeating a request means solving it again.
5. The same `request` hasn't been answered twice already in the last 5 seconds on this nonce. A new timestamp or counter doesn't help, because this counts the request, not the hash.
   Forecasts are only remade every 5 seconds, so nobody misses anything. It's counted for each nonce rather than for everyone, so two people in the same city don't block each other.

A request that fails 1 to 4 gets `429` with a fresh nonce in the body, so a client can solve it and retry straight away. One that fails 5 gets `429` with
`Retry-After`, and no new nonce.

## Difficulty follows demand

| Server load | Base `bits` | Average hashes | Plain JavaScript, 1.2 million hashes/s |
|---|---|---|---|
| Quiet | none needed | 0 | nothing |
| Normal | 12 | 4,096 | 3 ms |
| Busy | 15 | 32,768 | 27 ms |
| Very busy | 17 | 131,072 | 110 ms |
| **Most ever asked** | 18 | 262,144 | 220 ms |

Solving is luck: about 1 request in 100 takes over 4.6 times the average, so about 1 second at the cap. A slow phone could take a few times longer. Load moves the
difficulty up quickly and down slowly, so it doesn't bounce.

**Whoever asks most pays most.** The first `free` requests on a nonce cost the base difficulty, and each time that count doubles, the next ones cost one bit
more (twice the work), up to the cap. The web server limits how many nonces one address can get a minute, so a bot can't dodge this by asking for new
ones. That way the program never needs to see an address, just as now.

## Who has to do it

- **When it's quiet, nobody.** Existing adsb.lol-style clients keep working unchanged.
- **When it's busy, everyone but SkyTag,** which already sends its own code. Airspace 3D would solve it in the background.
- `/health` and `/v2/pow` never need it.
- **`/v2/all?path=1` never needs it either.** adsb.lol's license (ODbL 1.0, section 4.7) says you can't put technical measures on the data that restrict people's right to it unless a copy without them
  is at least as easy to get. A slowdown may not count as a restriction, but keeping one open door to the whole database avoids the question. It would be one shared
  copy, remade every 5 to 10 seconds, with its own rate limit, so it costs little to serve.

## Cost to the server

Measured in Python on the development machine; the server will be slower:

- **Checking an answer:** about 2 microseconds. Building a traffic answer takes about a thousand times longer.
- **Memory for used hashes:** about 9 MB for 100,000 at once. The list has a fixed limit. When it's full, the server refuses new answers until some expire,
  instead of growing.

## Why not Argon2

Argon2 is built to be slow and memory-hungry for whoever computes it, and the server has to compute it too, to check each answer. Bots could then swamp the server by
sending wrong answers. SHA-256 is work to solve and nearly free to check.

## What it can't do

- **It won't stop someone determined.** A graphics card solves the hardest puzzle here in well under a millisecond. This is aimed at ordinary scripts and careless scrapers.
- **It doesn't stop floods.** The web server's rate limit does that, and stays.
- **It costs people battery,** a little, when it's busy. Hence the cap, and nothing at all when it's quiet.
- **People sharing one address** (an office, some phone networks) share its nonce limit, so that limit has to be generous.

## Privacy

Nothing identifies anyone. Nonces are random and last a minute. Used hashes are kept in memory only, for as long as their nonce lasts, and recent requests for 5 seconds. Both hold only
hashes or rounded positions. No logs. Nonces do let the server tell that requests within that
minute came from the same caller, so clients should get a new one each minute rather than on a pattern.

## Building it, in order

1. Add `/v2/pow` and the check, but only **count** what would have been refused. No addresses or locations are recorded.
2. Teach Airspace 3D to solve it, and publish short Python and JavaScript examples.
3. Turn it on for busy times only. One setting turns it off again.

## To decide

1. **Should other clients work without it when it's quiet?** Suggested: yes.
2. **Is a cap of about a quarter second on average right?** Suggested: yes, starting at 18 bits.
3. **Should `/v2/all?path=1` stay open?** Suggested: yes, because of the license.
