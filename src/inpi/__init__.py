"""INPI, France's industrial property office, which keeps the national
company register (RNE) and the annual accounts companies file with it.

``ftp``       the gentle fetch from INPI's FTP: one connection, paced,
              resumable, off-peak, every file kept once.
``accounts``  the filed annual accounts ("comptes annuels") into the stats
              store's ``inpi`` schema.
"""
