# taper-fonts

A small collection (5) of open-source kindle fonts inspired by bionic reading, where each word starts bold and gradually tapers off into regular text.
## Background

This project is inspired by Bionic Reading, invented by Swiss typographer Renato Casutt in 2009 on the premise that bolding the first few letters of each word gives your eyes visual anchors so your brain can intuitively fill in the rest. 

A 2022 study of around 2,000 people found no statistically significant improvement in reading speed but plenty of people (myself included) still find it makes long blocks of text noticeably easier to focus on. Sometimes it does feel like you're reading faster but who knows.

Instead of just bolding the first half of each word and cutting straight to regular, I pulled five open-source variable fonts from [Google Fonts](https://fonts.google.com/) and modified them so the weight **tapers** down gradually across the opening letters of each word. Because all of the logic lives inside the font files themselves, they work natively on Kindle without modifying EPUBs.

## How It Works

Kindle fonts are stored as `.ttf` files, and `.ttf` files have a built-in table called **`GSUB`** (Glyph Substitution) where you can code rules that swap one letter drawing for another based on its neighbors. Normally, fonts use this for things like connecting cursive letters or changing how Arabic letters look depending on whether they're at the start, middle, or end of a word.

The catch is that bold and regular fonts are usually completely separate `.ttf` files, and a `GSUB` table can only swap between letter drawings that live inside the *same* file.

So `build.py` does three things to each variable font from Google Fonts:

1. **Slices 4 weights out of the variable font** (one regular base weight plus three progressively heavier weights, calibrated by ink thickness so all five fonts look consistent on e-ink) and packs all of those letter drawings into a single `.ttf` file.
2. **Adds `GSUB` rules** that look at how many letters are in each word and swap the first few letters to step smoothly from heaviest → medium → light → regular (keeping 1-letter words subtle, treating punctuation and dashes as word breaks, and leaving contraction endings like `'t` or `'s` alone).
3. **Copies over the kerning (`GPOS`)** so letter spacing stays tight even when a bold letter sits right next to a regular one.

When you open a book, the Kindle reads the whole `.ttf` (+ `GSUB`) and applies those swaps as it renders each page.

## How to Install on Kindle

1. **Download the fonts:** Click **Code → Download ZIP** at the top of this page, or open any folder inside `fonts/` and download the `.ttf` files you want.
2. **Connect your Kindle via USB:**
   - **Windows & older Kindles (pre-2024):** Your Kindle will show up like a normal USB drive. Open it and go to the `fonts` folder.
   - **macOS with 2024+ Kindles (12th gen Paperwhite, Colorsoft, Scribe, etc.):** Newer Kindles use MTP and won't show up in Finder. Download Amazon's official [Send to Kindle](https://www.amazon.com/sendtokindle/mac) app. You want to open the 2nd option 'Send to Kindle app for Mac' and click on the yellow button. Once downloaded, click 'Open USB File Manager' in the top right. A Finder-like window will open showing your Kindle's folders. We care about the `fonts` folder.
3. **Drop in the `.ttf` files:** Copy all four `.ttf` files (`Regular`, `Italic`, `Bold`, `BoldItalic`) for each font you want directly into the Kindle's `fonts` folder.
   - Copy *only* the `.ttf` files—leave `OFL.txt` and `.zip` files out, and don't put them inside subfolders.
   - *(Why 4 files? `Regular` and `Italic` have the weight-tapering rules for body text, while `Bold` and `BoldItalic` stay solid bold so chapter titles and bolded text still look normal.)*
   - *(Why is OFL.txt in every folder? The open-source license requires me to include the original copyright and license file whenever I modify and share these fonts on GitHub. Your kindle doesn't need it.)*
4. **Select the font on your Kindle:** Safely eject your Kindle, open a book, tap the top of the screen → **Aa** → **Font** → **Font Family**, and pick your `Taper ...` font.
   - *(Works on `.epub` books sent via Send to Kindle, `.azw3`, and `.kfx` files. Older `.mobi` files don't support custom fonts.)*



## Font Previews

### [Taper Baskervville](fonts/TaperBaskervville/)
Classic book serif.

![Taper Baskervville preview](previews/taper-baskervville.png)

### [Taper Cormorant Garamond](fonts/TaperCormorantGaramond/)
Sharper, slightly more dramatic editorial serif.

![Taper Cormorant Garamond preview](previews/taper-cormorant-garamond.png)

### [Taper Montserrat](fonts/TaperMontserrat/)
Clean geometric sans-serif.

![Taper Montserrat preview](previews/taper-montserrat.png)

### [Taper Playfair Display](fonts/TaperPlayfairDisplay/)
High-contrast serif with stronger bold anchors.

![Taper Playfair Display preview](previews/taper-playfair-display.png)

### [Taper Saira](fonts/TaperSaira/)
Crisp, slightly condensed-feeling sans-serif.

![Taper Saira preview](previews/taper-saira.png)



## Want to Tweak the Bolding?

All of the fonts in this repo are generated by `build.py`. Instead of guessing raw weight numbers, the script measures each font's actual ink thickness and solves for the four fade steps automatically.

Near the top of `build.py`, find the font you want inside `FAMILIES` and adjust two numbers:

- **`base_weight`**: how heavy the normal, unbolded second half of each word is (around `340`–`400`)
- **`target_contrast_ratio`**: how much darker the bold start of each word is compared to the base (`2.00` = roughly 2× the ink)

For example, to tweak Montserrat:

```python
# Default
FamilySpec(
    ...
    ofl_dir="montserrat",
    base_weight=395.0,
    target_contrast_ratio=2.00,
    max_weight_param=900.0,
)

# Stronger bolding (bump contrast up)
    base_weight=395.0,
    target_contrast_ratio=2.25,

# Subtler fade (dial contrast down)
    base_weight=400.0,
    target_contrast_ratio=1.65,
```

*(You can also tweak `TAPER_FRACTIONS = (0.33, 0.68, 1.00)` near the top of `build.py` to change how steeply the three bold tiers step down into regular text.)*

Save `build.py`, then regenerate the `.ttf` files (add `--families` to rebuild just one font):

```bash
pip install fonttools
python3 build.py --fonts-only
# or just one font:
python3 build.py --families montserrat --fonts-only
```



## Licenses

- **`build.py`** is MIT licensed (see [LICENSE](LICENSE)).
- **Fonts** keep their original SIL Open Font License 1.1 (`OFL.txt` is included in each font's folder):
  - **Baskervville** — The Baskervville Project Authors (ANRT)
  - **Cormorant Garamond** — Christian Thalmann (Catharsis Fonts)
  - **Montserrat** — Julieta Ulanovsky and The Montserrat Project Authors
  - **Playfair Display** — Claus Eggers Sørensen and The Playfair Display Project Authors
  - **Saira** — Hector Gatti and the Omnibus-Type team
