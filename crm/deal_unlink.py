# GATE-DEAL-UNLINK-ON-TRASH-OK
"""Coupe les liens d'activite qui bloquent la suppression d'un CRM Deal.

Appele par le hook `on_trash` (cf. hooks.py), donc AVANT le controle de
liens de `frappe.model.delete_doc` (l.176 vs l.184).

Pourquoi c'est necessaire : un CRM Deal est reference par des tables
transverses (`tabDynamic Link` pour les Contacts, `Event Participants`
pour les rendez-vous) qui ne sont pas dans `ignore_links_on_delete` et que
`delete_doc` ne nettoie jamais. Aucun de ces liens n'est un champ du deal :
l'interface ne peut pas les casser, et la suppression echoue sur le premier
lien trouve — sans recours possible dans l'UI.

Deux garde-fous, tous deux dynamiques :

  * on ne touche pas aux doctypes que `delete_doc` ignore deja : ils ne
    bloquent rien, et les modifier est inutile et couteux (verrous sur
    Communication / Comment) ;
  * on ne coupe que le contexte d'activite, jamais une piece commerciale
    (`is_submittable`) : un devis qui reference le deal continue de bloquer
    sa suppression, c'est voulu.
"""

import frappe


def _carte_liens():
	"""get_dynamic_link_map pour CRM Deal, memoisee sur la requete.

	Sans ce cache, frappe reconstruit la carte a chaque appel : le hook
	ajoutait ~12 s a CHAQUE suppression.
	"""
	cle = "_athena_crm_deal_link_map"
	cache = getattr(frappe.local, cle, None)
	if cache is None:
		from frappe.model.dynamic_links import get_dynamic_link_map
		cache = get_dynamic_link_map().get("CRM Deal", [])
		setattr(frappe.local, cle, cache)
	return cache


def _deja_ignore(parent_doctype):
	"""`delete_doc` ignore-t-il deja ce doctype ?

	La liste vient du hook `ignore_links_on_delete` : on la lit a
	l'execution plutot que d'en coder une copie qui divergerait.
	"""
	try:
		return parent_doctype in set(frappe.get_hooks("ignore_links_on_delete") or [])
	except Exception:
		return False


def _doit_couper(parent_doctype):
	"""Faut-il couper le lien de `parent_doctype` vers le deal ?

	Non si `delete_doc` l'ignore deja (aucun blocage, et le modifier est
	couteux) ; non si le parent est une piece commerciale engageante
	(`is_submittable`) — un devis doit continuer de bloquer la suppression.
	"""
	if parent_doctype == "Dynamic Link":
		# la table transversale elle-meme : lien d'indexation, invisible
		# dans l'interface, et il bloque la suppression.
		return True
	if _deja_ignore(parent_doctype):
		return False
	try:
		return not frappe.get_meta(parent_doctype).is_submittable
	except Exception:
		# meta introuvable : prudence, on ne touche pas
		return False


def _lignes_concernees(parent_doctype, champ, valeur):
	"""Combien de lignes l'UPDATE toucherait-il ?

	On compte AVANT de modifier, avec le meme filtre que l'UPDATE. Deux
	raisons : ne pas lancer un UPDATE qui balaierait une table entiere, et
	ne pas modifier des millions de lignes sans le savoir.

	Le filtre inclut `reference_doctype` quand la colonne existe : les
	index de ces tables commencent par le type, pas par le nom, donc un
	filtre sur le seul nom force un scan complet (mesure en production :
	244 235 lignes parcourues, 3 000 000 de verrous poses, pour 510 lignes
	modifiees — le site entier s'est retrouve bloque).
	"""
	try:
		colonnes = {c[0] for c in frappe.db.sql(
			"""select column_name from information_schema.columns
			   where table_schema = database() and table_name = %s""",
			("tab" + parent_doctype,),
		)}
	except Exception:
		return -1

	if "reference_doctype" in colonnes:
		try:
			return frappe.db.sql(
				"""select count(*) from `tab%s`
				   where `%s`=%%s and `reference_doctype`=%%s"""
				% (parent_doctype, champ),
				(valeur, "CRM Deal"),
			)[0][0]
		except Exception:
			pass
	try:
		return frappe.db.sql(
			"""select count(*) from `tab%s` where `%s`=%%s"""
			% (parent_doctype, champ),
			(valeur,),
		)[0][0]
	except Exception:
		return -1


# Au-dela de ce nombre de lignes, on ne modifie pas (cf. on_deal_trash).
PLAFOND = 500


def on_deal_trash(doc, method=None):
	"""Coupe les liens d'activite qui empecheraient la suppression du deal."""
	if doc.doctype != "CRM Deal":
		return

	coupes = []

	# 1. tabDynamic Link : Contact -> CRM Deal, Address -> CRM Deal.
	try:
		n = frappe.db.sql(
			"""select count(*) from `tabDynamic Link`
			   where link_doctype=%s and link_name=%s""",
			("CRM Deal", doc.name),
		)[0][0]
		if n:
			frappe.db.sql(
				"""delete from `tabDynamic Link`
				   where link_doctype=%s and link_name=%s""",
				("CRM Deal", doc.name),
			)
			coupes.append("%d Dynamic Link" % n)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "deal_unlink: dynamic link")

	# 2. Les champs `Dynamic Link` pointant un CRM Deal (Event Participants,
	#    CRM Task, FCRM Note, CRM Notification...).
	for df in _carte_liens():
		if df.parent == "Dynamic Link":
			continue
		if not _doit_couper(df.parent):
			continue
		try:
			# On compte d'abord : un UPDATE filtre sur le seul nom force un
			# scan complet (pas d'index sur cette colonne en tete), ce qui a
			# deja bloque le site en production.
			n = _lignes_concernees(df.parent, df.fieldname, doc.name)
			if n == 0:
				continue
			if n < 0 or n > PLAFOND:
				frappe.log_error(
					"CRM Deal %s : %s.%s ignore (%s lignes, plafond %s)"
					% (doc.name, df.parent, df.fieldname, n, PLAFOND),
					"deal_unlink: plafond",
				)
				continue
			frappe.db.sql(
				"""update `tab%s` set `%s`=null
				   where `%s`=%%s and `reference_doctype`=%%s"""
				% (df.parent, df.fieldname, df.fieldname),
				(doc.name, "CRM Deal"),
			)
			coupes.append("%d %s.%s" % (n, df.parent, df.fieldname))
		except Exception:
			# table ou champ absent, ou pas de colonne reference_doctype :
			# on retente sans le filtre de type, en restant borne par PLAFOND
			try:
				n = _lignes_concernees(df.parent, df.fieldname, doc.name)
				if 0 < n <= PLAFOND:
					frappe.db.sql(
						"""update `tab%s` set `%s`=null where `%s`=%%s"""
						% (df.parent, df.fieldname, df.fieldname),
						(doc.name,),
					)
					coupes.append("%d %s.%s" % (n, df.parent, df.fieldname))
			except Exception:
				continue

	if coupes:
		frappe.logger("crm.deal_unlink").info(
			"CRM Deal %s : liens d'activite coupes avant suppression -> %s"
			% (doc.name, ", ".join(coupes))
		)
