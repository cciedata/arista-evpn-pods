"""Pod and hall diagrams (Graphviz DOT + SVG) and per-pod cable schedules (CSV), from Infrahub data only.

model.py  query replies -> plain model (pure)
build.py  model -> DOT / CSV text and the coverage checks (pure)
fetch.py  paged GraphQL reads (infrahub-sdk) and the SVG render (Graphviz dot)
"""
