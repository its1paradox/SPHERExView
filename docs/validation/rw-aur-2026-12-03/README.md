# RW Aur spectrum comparison

The September 2025 visit at ICRS 76.9560675°, +30.4013261° reproduces the empty hosted aperture plot. No exposure at the field center passed the local-background requirement. Changing to usable aperture pixels alone still produced zero points. The empty-state guidance now counts the available alternatives at the selected grid point. A separate IRSA point-source fit can be requested for that position and epoch.

![Measurements from the three extractions, with independent vertical scales](comparison.png)

## September 1–20, 2025

The public viewer served the same comparison asset as Git revision 0177f66. The wide-survey DR1 + QR3 inventory for a 400″ field contained 381 observations. The first visit contained 135 DR1 inputs. The 65 × 65 output grid places its central pixel at the exact requested position. The aperture radius was 12.4″, the annulus was 18.6–31.0″, the output pixel scale was 6.2″, and the recipe subtracted the delivered ZODI model.

| Aperture selection | Source-masked local annulus subtracted | Local sky retained |
| --- | ---: | ---: |
| Complete only | 0 | 11 |
| All usable pixels, including complete | 0 | 108 |

There were 119 exposure records in the spectrum. In the strict local-sky view, 102 fell in the incomplete-aperture category, 11 otherwise measurable complete apertures lacked local sky, and six lacked valid measurements at this position. These categories report one omission reason per exposure. Local sky was unavailable for **all 108** otherwise measurable aperture sums. The 11 complete samples were all D1. Counts for usable sums by detector were 19, 18, 19, 15, 18 and 19. Among those 108 exposures, 77 had OVERFLOW and 68 had BLOOM at the native pixel nearest to the source. These flags overlap. Partial apertures can lose most of the stellar light even when a large fraction of the geometric area survives.

## Cross-checks

- **SPHERExView.** Matched the public archive inventory and the AstroToolBox cache on observation ID and detector. Replayed the production native loader on 108 science-bearing cutouts at the center, using the exposure-specific spectral and solid-angle calibrations. For the other 27 first-visit inputs, fetched the production-sized IRSA cutouts and ran the full grid to retain off-center contributions and reproduce selection counts. The resulting [center-cell records](apertures.csv) include archive URLs and UTC MJD. Flux is in µJy, variance in µJy², wavelengths in µm and coverage in fractions of geometric area. Blank cells denote unavailable estimates. The frontend regression replays these 119 records through the saved-result route and verifies the visible samples, settings and PSF-fit link.
- **Independent numerical integration.** Recomputed the usable aperture flux, variance and weighted wavelength for one exposure per detector with 96 × 96 subpixels per native pixel and celestial separations, using the independent integrator in the earlier [audit script](../../../scripts/audit_spectrum_comparison.py). The maximum relative differences were 0.016% in flux and 0.036% in variance. These tolerances check the numerical estimator on the surviving pixels. [Per-exposure differences](independent.json)
- **AstroToolBox.** Replayed the unmodified 4.6.1 JAR (SHA-256 96164899c206839bb251cbe559ac0e0877f91b20157fdd66866c4c0b24962076) using the existing [Java adapter](../../../scripts/CompareAstroToolBox.java) with this target, 400″ field, two-pixel radius and the target cache directory. Its 335 cached cutouts across three visits gave 328 measurements, 289 after outlier rejection and 98 plotted bins. The bin at 4.474194 µm was 700,560 µJy, reproducing the prominent point in the screenshot. In all 108 matched first-visit measurements, no finite, source-free candidate passed the reference mask in its four-to-six-pixel annulus. Its background fallback permits SOURCE-flagged pixels when that initial selection is empty. The resulting curve combines visits and inherits both core losses and a different background estimate. [Reference bins](astrotoolbox-binned.csv) · [AstroToolBox aperture implementation](https://github.com/fkiwy/AstroToolBox/blob/6dab9013c558262e99768b88d34be8fa6aa78635/src/main/java/astro/tool/box/spherex/SpherexPipeline.java)
- **IRSA.** Submitted an independent point-source fit at the exact coordinates from September 1 through September 20 UTC using a 15-pixel background region. IRSA returned 112 finite DR1 fluxes with positive formal uncertainties. Of these, 101 carry the nearby-bad-pixel summary flag (bit 32). The other 11 are all D1. The flux and flag columns should be examined together. The fit assumes a point source at the supplied position. Variability, blending and masked cores limit interpretation of the combined spectral shape. [Original IRSA VOTable](irsa-psf.vot) · [IRSA flag definitions](https://irsa.ipac.caltech.edu/data/SPHEREx/docs/SPHEREx_Expsupp.pdf#page=45)

## Release verification

### Server-retained replay

A loopback replay used the 65 × 65 FITS cube and full JSON from the previously
verified AWS September visit. Across all 119 exposures, every aperture map
matched the corresponding legacy map byte for byte after conversion to display
row order and little-endian float32. The production browser bundle requested
one overview (2,603,736 bytes) and one spectrum cell (9,561 bytes). The former
workflow transferred 71,764,838 bytes including automatic FITS and manifest
downloads. These are uncompressed payload sizes. Compressing each payload with
gzip gave 705,758 and 28,517,513 bytes respectively.

The browser reproduced all 11 complete and 108 usable CSV rows, including 97
partial apertures, with the local sky retained. A second visit returned the
same completed job ID and IndexedDB contained zero science payloads. This replay
measures transfer and result reuse. Cold archive processing time depends on
the field and archive availability.

### Original extraction check

All 163 backend tests and 88 frontend tests passed. A headless Edge run loaded the production bundle with the real center-cell measurements, selected the 108-exposure option and verified the exported CSV contained 108 rows, identified 97 partial apertures and recorded local sky retention. The saved-result integration test also checks that changing this selection submits no new comparison job.
