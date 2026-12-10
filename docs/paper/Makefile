.PHONY: all pdf figures clean

all: pdf

figures:
	uv run --with matplotlib python scripts/generate_figures.py

pdf: main.tex references.bib
	xelatex -interaction=nonstopmode main.tex
	bibtex main
	xelatex -interaction=nonstopmode main.tex
	xelatex -interaction=nonstopmode main.tex
	mv -f main.pdf paper.pdf

clean:
	rm -f main.aux main.bbl main.blg main.log main.out main.toc main.fdb_latexmk main.fls
