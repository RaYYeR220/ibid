#let ibid-book(family, body, label: none, title: none) = {
  let cover-title = if title != none { title } else { "The " + family + " family \u{2014} stories" }
  set document(title: if title != none { title } else { "The " + family + " family: stories" })
  set page(
    paper: "a5",
    margin: (x: 18mm, y: 22mm),
    numbering: "1",
    number-align: center,
  )
  set text(font: "Libertinus Serif", size: 11pt, lang: "en")
  set par(justify: true, leading: 0.7em, first-line-indent: 0pt)
  show heading.where(level: 1): it => {
    pagebreak(weak: true)
    v(8mm)
    text(size: 22pt, weight: "bold", it.body)
    v(4mm)
  }
  show heading.where(level: 3): it => {
    v(4mm)
    text(size: 12pt, style: "italic", it.body)
  }
  show footnote.entry: set text(size: 9pt)
  show link: set text(fill: rgb("#1f4e79"))

  page(numbering: none)[
    #align(center + horizon)[
      #text(size: 28pt, weight: "bold")[#cover-title]
      #v(6mm)
      #text(size: 14pt, style: "italic")[Told to Ibid]
      #if label != none [
        #v(10mm)
        #text(size: 10pt)[#label]
      ]
    ]
  ]
  page(numbering: none)[
    #text(size: 22pt, weight: "bold")[Contents]
    #v(6mm)
    #outline(title: none, depth: 1)
  ]
  counter(page).update(1)
  body
}
