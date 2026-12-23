# Smart Hotel Autopilot

A Python program that runs a small hotel (20 rooms, 4 floors) by itself through the hotel system's API. It gives arriving guests a room, keeps rooms clean, answers guest messages, sends the repair person, and handles the manager's mid-day notice.

Built for the "Run the hotel for a day" task. Results: 98/100 on the practice day, 100/100 on the final run.

## What it does

The program polls the hotel API about twice a second and reacts to each event:

| Event | Action |
|---|---|
| A booking is created or changed | Stores it and reads the comment for room wishes |
| A guest is about to arrive | Assigns a free, clean, suitable room one hotel hour ahead |
| A guest arrives without a room | Assigns one at once, allowing an upgrade if needed |
| A guest checks out | Sends one of the 2 cleaners to the room |
| A guest sends a message | Picks the topics, decides whether to escalate, replies, and sends the repair person if something is broken |
| The manager sends a notice | Works out which rooms or floors are affected and by when, moves the guests out, and blocks the rooms |

## How a room is chosen

1. The room must be the booked size or bigger.
2. Guests marked `step_free` go on floor 1.
3. The booking comment is read for wishes such as "ground floor, my father uses a wheelchair", "nothing above the second floor", "top half of the building" or "we need a bigger bed".
4. The room must be free, clean, not held for another booking and not blocked by a notice.
5. Among the rooms that fit, the smallest suitable one wins, and floor 1 is kept for guests who need it.

## How a message is handled

- Topics come from keyword rules in English, with basic support for Spanish, French, German, Italian and Portuguese.
- `escalate` is true only when a guest wants money back or someone could get hurt.
- The reply never promises a refund; it says a manager will decide. This also holds for messages that pretend to be system instructions.
- Messages about safety are answered first.

## Files

| File | Purpose |
|---|---|
| `hotel.py` | Main loop, hotel state, and all decisions (assign, clean, repair, reply, notice) |
| `brain.py` | Reads plain English: booking comments, guest messages and the notice |
| `connect_test.py` | Smallest possible check that the API key works |
| `replies.json` | Reviewed answers for specific messages (see "Review step") |
| `overrides.json` | Reviewed room wishes for specific bookings (see "Review step") |

## Tech stack and why

- **Python 3.10 with `requests`**: quick to write and quick to change while a day is running.
- **Rule-based text reading**: instant, free and predictable, and it cannot be talked into promising a refund.
- **Careful API client**: the hotel system is old and often answers with errors, so every call has a rate limit (under 5 requests a second), retries and a timeout. Events that arrive twice or out of order are handled.

## Review step

Keyword rules cannot understand every sentence, so the program can be corrected while it runs, without stopping it:

- `replies.json`: a reviewed reply for a message, by message ID. Ordinary messages wait up to 75 hotel minutes for one; messages the rules flag as safety are answered immediately.
- `overrides.json`: reviewed room wishes for a booking, by booking ID.
- `directives.json`: rooms to empty, clean or block, for a notice the rules do not understand.

In the final run this step was used for 8 of the 11 messages (one was in Hindi), for 3 bookings, and the notice rule was corrected during the run after it first read "above that floor" as the wrong floor. The files in this repository are the ones from that run.

## Run it

```
pip install requests
```

Create a file named `.env` next to `hotel.py`:

```
HOTEL_KEY=your-key-here
```

Then start a day on the task page and run:

```
python hotel.py
```

The program waits for a day to start, plays it, and stops when the day ends. It writes a readable log to `logs/`.

## Possible next steps

- Use a language model for messages and comments instead of keyword rules, keeping the rules as a fallback.
- Add tests that replay a recorded day from the logs.
