# GATE-CRM-SPAM-CHAIN-OK
"""Chaine Spam : Deal -> Lead -> suppression. Et pas de Deal sur Lead Junk.

Le CRM est un SPA Vue : les Client Scripts n'y sont jamais evalues
(`frappe.ui.form` absent de `frontend/src/`). Ces regles vivent donc cote
serveur, dans l'image, et s'appliquent quel que soit le chemin — fiche,
liste, API, scheduler.
"""

import frappe

DEAL_JUNK = "Junk"
LEAD_JUNK = "Junk"


def _junk_lead_status():
	"""Statut « Junk » cote CRM Lead, ou le premier statut de type Lost."""
	if frappe.db.exists("CRM Lead Status", LEAD_JUNK):
		return LEAD_JUNK
	return frappe.db.get_value("CRM Lead Status", {"type": "Lost"}, "name")


def _deal_is_junk(status):
	"""Le deal est-il explicitement en Junk ?

	On compare le LIBELLE, jamais le type : cote Deal, « Non qualifie » est
	aussi de type `Lost`. Le confondre avec Junk supprimerait des affaires
	reellement perdues, ce qui n'est pas demande.
	"""
	if not status:
		return False
	return status.strip().lower() in (DEAL_JUNK.lower(), "spam")


def _lead_is_junk(lead):
	if not lead:
		return False
	try:
		statut = frappe.db.get_value("CRM Lead", lead, "status")
	except Exception:
		return False
	if not statut:
		return False
	cible = _junk_lead_status()
	return bool(cible) and statut == cible


def _supprimer_deal(name, motif):
	"""Supprime le deal en differe, via delete_doc (donc avec on_trash)."""
	def _supprimer():
		if not frappe.db.exists("CRM Deal", name):
			return
		try:
			frappe.delete_doc("CRM Deal", name, force=True,
							 ignore_permissions=True)
			frappe.logger("crm.spam").info(
				"CRM Deal %s supprime (%s)" % (name, motif))
		except Exception:
			frappe.log_error(frappe.get_traceback(),
							 "deal_spam: suppression %s" % name)

	frappe.db.after_commit.add(_supprimer)


def on_deal_update(doc, method=None):
	"""Deal en Junk -> son Lead passe en Junk, puis le Deal est supprime."""
	if doc.doctype != "CRM Deal":
		return
	if not _deal_is_junk(doc.status):
		return

	# 1. Propager vers le Lead.
	lead = doc.lead
	if lead and frappe.db.exists("CRM Lead", lead):
		statut_lead = _junk_lead_status()
		actuel = frappe.db.get_value("CRM Lead", lead, "status")
		if statut_lead and actuel != statut_lead:
			try:
				frappe.db.set_value("CRM Lead", lead, "status", statut_lead,
									update_modified=False)
				frappe.logger("crm.spam").info(
					"CRM Lead %s passe en %s (deal %s en Junk)"
					% (lead, statut_lead, doc.name)
				)
			except Exception:
				frappe.log_error(frappe.get_traceback(),
								 "deal_spam: propagation lead")

	# 2. Supprimer le deal.
	_supprimer_deal(doc.name, "statut Junk")


def on_deal_after_insert(doc, method=None):
	"""Un Deal qui nait sur un Lead deja Junk ne survit pas.

	C'est le cas des emails entrants : `receive._create_reference_document`
	cree le Deal avant que quoi que ce soit ne regarde le statut du Lead.
	On ne peut pas empecher l'insertion depuis un hook `before_insert` sans
	faire echouer toute la reception du message ; on retire donc le deal
	juste apres, ce qui donne le resultat attendu : pas de deal de spam.
	"""
	if doc.doctype != "CRM Deal":
		return
	if _deal_is_junk(doc.status):
		return
	if not _lead_is_junk(doc.lead):
		return

	frappe.logger("crm.spam").info(
		"CRM Deal %s cree sur le Lead Junk %s : suppression"
		% (doc.name, doc.lead))
	_supprimer_deal(doc.name, "lead %s en Junk" % doc.lead)
