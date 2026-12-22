"""Fixed chat content that shows every supported format, without a paid model.

Send "formatting showcase" to the dummy provider to stream it, or build the
whole conversation from an Odoo shell::

    from odoo.addons.llm_dummy.showcase import create_showcase_thread
    create_showcase_thread(env)
    env.cr.commit()
"""

from markupsafe import Markup

SHOWCASE_REQUEST = "formatting showcase"
SHOWCASE_THREAD = "Formatting showcase"

DIAGRAM = """flowchart LR
    A[Patient books] --> B{Insured?}
    B -->|Yes| C[Direct billing]
    B -->|No| D[Pay at desk]"""

SHOWCASE_MARKDOWN = (
    r"""# Formatting showcase

Voici nos **services** et leurs *prix* :white_check_mark:

| Service | Prix | Note |
|:--------|-----:|:----:|
| Examen visuel général + OCT | $135.00 | **Populaire** ✅ |
| Examen visuel général | $95.00 | `EX-95` |
| Suivi \| lentilles | ~~$70.00~~ $60.00 | [Détails](https://example.com/suivi) |
| Autres rapports | À déterminer | :warning: |

## Text

Bold **strong**, *emphasis*, ***both***, ~~removed~~, <u>underlined</u>, H<sub>2</sub>O, x<sup>2</sup> and `inline :x: code`.
Second line of the same paragraph.

> A quote with **bold** text.
>
> - and a list

---

## Lists

1. First step
   - Nested point
     1. Third level
2. Second step

- [x] Completed task
- [ ] Open task

## Links, emoji and image

https://example.com/a_b_c and [a named link](https://example.com).
Emoji ✅ :heavy_check_mark: :check_mark: :check*mark* :x: :rocket: 👩‍⚕️ and an unknown :not_an_emoji:.

![Company logo](/web/image/res.company/1/logo)

## Code

```python
def total(prices):
    # :x: and | pipes | stay as typed
    return sum(prices) * 1.15
```

## Math

A visit costs $135.00 or $95.00. The lens formula is \(\frac{1}{f} = \frac{1}{d_o} + \frac{1}{d_i}\) and:

$$
\bar{x} = \frac{1}{n} \sum_{i=1}^{n} x_i
$$

## Diagram

```mermaid
"""
    + DIAGRAM
    + r"""
```

<details><summary>More information</summary>

Hidden **details** with a list:

- one
- two

</details>

A statement with a footnote.[^1]

[^1]: The footnote text.

| Wide | Column 2 | Column 3 | Column 4 | Column 5 | Column 6 | Column 7 | Column 8 |
|---|---|---|---|---|---|---|---|
| Scrolls inside its box | Lorem ipsum | Lorem ipsum | Lorem ipsum | Lorem ipsum | Lorem ipsum | Lorem ipsum | Last cell |

End of showcase."""
)

INVALID_MARKDOWN = r"""These parts cannot be drawn, so the source stays readable.

```mermaid
flowchart LR
    A[Broken --> 
```

$$
\frac{1}{
$$

<script>window.__llmXss = 1</script>
<img src=x onerror="window.__llmXss = 1">
[unsafe link](javascript:window.__llmXss=1) and ![remote picture](https://example.com/pixel.png)

Checked."""

LEGACY_TABLE_BODY = Markup(
    "<p>| Service | Prix |<br>|---|---|<br>"
    "| Examen | $95.00 :check<em>mark</em>button: |</p>"
)


def _write_as_stored(message, body):
    """Store a body exactly as older versions did."""
    message.write({"body": body, "body_json": False})


def create_showcase_thread(env, user=None):
    user = user or env.user
    thread = env["llm.thread"].create(
        {
            "name": SHOWCASE_THREAD,
            "provider_id": env.ref("llm_dummy.llm_provider_dummy").id,
            "model_id": env.ref("llm_dummy.llm_model_dummy_chat").id,
            "user_id": user.id,
        }
    )
    partner = user.partner_id.id

    def ask(text):
        thread.message_post(body=text, llm_role="user", author_id=partner)

    def answer(text):
        return thread.message_post(body=text, llm_role="assistant", author_id=False)

    ask("Older answer")
    _write_as_stored(answer("…"), LEGACY_TABLE_BODY)
    ask("Show content that cannot be displayed")
    answer(INVALID_MARKDOWN)
    ask("Show **everything** | as typed |")
    answer(SHOWCASE_MARKDOWN)
    return thread
