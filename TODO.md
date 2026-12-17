# Fund data follow-ups

- [x] Add fee and profile collectors for Handelsbanken, Länsförsäkringar,
  Nordnet, PLUSfonder, Storebrand, and Swedbank Robur.
- [ ] Expand fee and event history from dated issuer disclosures. Collect funds
  that closed or merged before the archive started when the source
  identifies their share classes.
- [x] Check Finansinspektionen's quarterly XML against the share-class registry.
  Use it to backfill fund assets, holdings, and other fields with verified
  coverage.
- [x] Add quarterly snapshots of assets under management and the largest
  holdings, with fund identifiers that let multiple share classes reference
  a single portfolio.
- [ ] Calculate total returns from NAV and distributions where the
  ex-distribution dates are known. Account for splits and merger conversion
  ratios.
- [ ] Evaluate SFDR disclosures and reported fund flows as additional datasets.
