# QC reference tables

Used by `agent/qc_evidence.py` to work out QC thresholds before the model is asked.
When nothing here matches a dataset, the tool's default value is used.

- **mito_reference.csv**: mitochondrial % per species, and tissues known to run higher.
  - Rows with tissue `any` give the species-wide threshold.
  - Rows with `elevated = yes` flag tissues whose healthy cells often exceed it. For those, the
    dataset's own distribution decides whether to go above the species threshold.
  - `match` is a case-insensitive regular expression run against the dataset's organ part and
    selected cell types.
- **doublet_reference.csv**: expected doublet (multiplet) rate per library construction method.
  - The first row whose `match` fits the dataset's "Library Construction Method" is used, so
    more specific rows come first.
  - A row with no rate means the rate can't be calculated for that method, so the default is kept.

## Sources

- Osorio D, Cai JJ. Systematic determination of the mitochondrial proportion in human and mice
  tissues for single-cell RNA-sequencing data quality control. *Bioinformatics*
  2021;37(7):963–967. doi:10.1093/bioinformatics/btaa751.
  - The per-tissue boxplots (Fig. 1C–D, data in github.com/dosorio/mtProportion) are not copied
    here. Those distributions stop near 15%, so they describe cells that were already filtered
    and can't serve as thresholds.
  - Only the thresholds and tissue lists stated in the paper's text are used.
- Mercer TR, et al. The human mitochondrial transcriptome. *Cell* 2011;146(4):645–658.
  (Bulk RNA-seq; used only for the human heart row.)
- 10x Genomics. Chromium Next GEM Single Cell 3' HT v3.1 technical note, CG000422 Rev A.
