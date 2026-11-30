# Design: the connect window

One small card per step, centred on the page. Fewest words; nothing a person has to decode. Pictures of every step, with example data: [docs/design/](docs/design/).

```
┌───────────────────────────────────────────┐  ← 3 px accent line
│ (C) Claude · Nextcloud                    │  ← circle: the assistant's initial
│                                           │
│ Connect Nextcloud to Claude               │  ← title
│ Claude will use Nextcloud as you, with    │  ← one lead line
│ your own rights — nothing more.           │
│                                           │
│ Nextcloud web address                     │
│ [ cloud.example.com                     ] │  ← the example is inside the box
│ [              Continue                 ] │
│                 Not now                   │
│                                           │
│        English  Français  Deutsch         │
│      Nextcloud connector · open source    │  ← links to the source code
└───────────────────────────────────────────┘
```

## The steps

| # | Step | Title | Content | Buttons |
|---|---|---|---|---|
| 1 | Address | **Connect Nextcloud to {Assistant}** | the lead line; the box "Nextcloud web address" with `cloud.example.com` inside; an error turns the border orange and says what to do under the box | **Continue** · Not now |
| 2 | Grant access | **Connect Nextcloud to {Assistant}** | "Connecting to **host** · Change" (no Change when the address was in the connector's own address); the **Next:** box: 1. Open Nextcloud ↗ (its own approval page, new tab) 2. Click Log in, then Grant access 3. Come back here; the small link "Paste an app password instead". The page reloads itself every 3 s, without script, and moves on once access is granted | Not now |
| 2b | Paste | **Connect Nextcloud to {Assistant}** | "Connecting to **host** · Change"; the **Next:** box: 1. Open Nextcloud ↗ 2. Your picture › Settings › Security › Create new app password 3. Paste both below; the boxes "User name" and "App password". After three Grant access starts in one sign-in, this step opens by itself with "Too many tries. Paste an app password instead." | **Connect** · Not now |
| 3 | Connected | **Nextcloud is connected to {Assistant}.** (green) | "Signed in as {name} ({email})"; "You can go back to {Assistant} now."; small "Not the right account? Delete the app password in Nextcloud, then connect again." The page returns to the assistant by itself. | Back to {Assistant} |
| 4 | Didn't connect | **Nextcloud didn't connect. Nothing was changed.** (orange) | one line saying why and what to do, e.g. "Access was not granted in time. Try again." | **Try again** · Not now |

Only for an assistant the connector does not know, one more step before 3: **Allow "{name}"?**, with *"{name}" ({return host}) wants to use your Nextcloud. It is not an assistant we know: continue only if you added it yourself.* and *It will read and change what you can in Nextcloud, as {who}.*, then **Allow** · Not now. For a known assistant, pressing Connect is the consent.

## Words

- One title, one lead line, one action. No paragraph a person must read to succeed.
- Examples live inside the boxes.
- Green title = connected, orange title = didn't connect. Colours are for status only.
- No raw identifiers: a person's name and email, or nothing.
- Nextcloud's own words: *Log in*, *Grant access*, *Settings › Security › Create new app password*; an administrator's menu says *Personal settings*. In German: *die Nextcloud*.
- English, French and German for every word; the switch keeps the person on the same step.

## Colours and sizes

Dark is the default; light follows the system setting.

| Token | Dark | Light | Used for |
|---|---|---|---|
| page | `#101116` | `#F2F3F5` | page background |
| card | `#181B20` | `#FFFFFF` | the card |
| inset | `#1F242B` | `#F2F4F7` | the Next: box, input boxes |
| text | `#ECEDEF` | `#15181D` | titles and body |
| muted | `#9BA0A8` | `#5B616B` | lead line, "Not now", labels |
| foot | `#8F959E` | `#6B717B` | the small foot line |
| blue | `#5B97F5` | `#5B97F5` | main button (text `#101116`), links (light `#2F6FD6`) |
| green | `#6FD38A` | `#1E7B45` | "connected" title |
| orange | `#F0A24A` | `#A85A10` | "didn't connect" title, errors |
| accent | `#3FA080` | `#3FA080` | top line, focused box |
| circle | `#3FA080` | `#3FA080` | circle, letter `#101116` |

Every text pair has at least 4.5:1 contrast, the accent line and the focused box at least 3:1.

Card at most 26 rem wide, radius 14 px; at 390 px it fills the width with a 16 px gutter. Buttons are full width and at least 44 px tall. Checked at 390 and 1440 px, dark and light.
