import frappe
from frappe import _


def validate(doc, method):
	update_deals_email_mobile_no(doc)
	# GATE-CONTACT-CRM-DYNAMIC-LINK : modifier le doc en place, sans re-save()
	sync_crm_dynamic_links(doc)


# GATE-CONTACT-CRM-DYNAMIC-LINK
def sync_crm_dynamic_links(contact):
	"""Recopier sur le Contact les liens Deal / Lead portes par `tabCRM Contacts`.

	Frappe CRM ne tient que le sens Deal -> Contact : la table enfant
	`tabCRM Contacts` et le champ scalaire `CRM Deal.contact`. Rien n'est ecrit
	sur le Contact, donc sa fiche ne montre aucun deal, et le champ
	`contact_person` d'un devis ne peut pas se filtrer sur le deal courant :
	Frappe filtre les contacts par `Dynamic Link`, absent.

	La source de verite reste `tabCRM Contacts` : on ne fait que la refleter.

	APPROCHE ADDITIVE : on n'ajoute que les manquants, on ne retire jamais rien.
	Un contact sorti d'un deal garde son lien — visibilite > exactitude stricte,
	et un lien residuel ne casse aucune permission.

	`contact` peut etre un nom ou un document. Avec un document, on le modifie
	en place SANS le sauver : on est alors dans `validate()`, et re-sauver
	recurserait.
	"""
	is_doc = hasattr(contact, "doctype")
	if is_doc:
		if contact.doctype != "Contact" or contact.flags.ignore_crm_links:
			return
		doc = contact
		contact_name = doc.name
	else:
		contact_name = contact
		if not contact_name:
			return
		try:
			doc = frappe.get_doc("Contact", contact_name)
		except (frappe.DoesNotExistError, frappe.ValidationError):
			return
		if doc.flags.ignore_crm_links:
			return

	if not contact_name:
		return

	parents = frappe.db.sql(
		"""
		SELECT DISTINCT parent
		FROM `tabCRM Contacts`
		WHERE contact = %s AND parenttype = 'CRM Deal'
		""",
		(contact_name,),
		as_dict=True,
	)
	deals = {r.parent for r in parents if r.parent}

	# un deal peut aussi porter le contact dans son champ scalaire
	for deal in frappe.get_all("CRM Deal", filters={"contact": contact_name}, pluck="name"):
		deals.add(deal)

	# PERIMETRE : on ne traite QUE les contacts rattaches a un CRM DEAL.
	# Sans deal, on ne touche a rien.
	if not deals:
		return

	desired = {("CRM Deal", deal) for deal in deals}

	# et le CRM Lead DE CE DEAL -- jamais un lead isole
	for deal in deals:
		lead = frappe.db.get_value("CRM Deal", deal, "lead")
		if lead:
			desired.add(("CRM Lead", lead))

	current = {
		(link.link_doctype, link.link_name)
		for link in (doc.links or [])
		if link.link_doctype in ("CRM Deal", "CRM Lead") and link.link_name
	}

	# ADDITIF : on ne calcule que les manquants ; aucun remove()
	manquants = desired - current
	if not manquants:
		return

	for doctype, name in sorted(manquants):
		doc.append("links", {"link_doctype": doctype, "link_name": name})

	if is_doc:
		return

	doc.flags.ignore_crm_links = True
	doc.save(ignore_permissions=True)


def sync_links_for_document(doc, method=None):
	"""Point d'entree depuis CRM Deal : resynchroniser ses contacts."""
	names = set()
	for row in doc.get("contacts") or []:
		if row.contact:
			names.add(row.contact)
	if getattr(doc, "contact", None):
		names.add(doc.contact)
	for name in names:
		try:
			sync_crm_dynamic_links(name)
		except Exception:
			# ne jamais bloquer l'enregistrement du deal pour un lien secondaire
			frappe.log_error(
				title="CRM contact link sync failed",
				message=frappe.get_traceback(),
			)


def update_deals_email_mobile_no(doc):
	linked_deals = frappe.get_all(
		"CRM Contacts",
		filters={"contact": doc.name, "is_primary": 1},
		fields=["parent"],
	)

	for linked_deal in linked_deals:
		deal = frappe.db.get_values("CRM Deal", linked_deal.parent, ["email", "mobile_no"], as_dict=True)[0]
		if deal.email != doc.email_id or deal.mobile_no != doc.mobile_no:
			frappe.db.set_value(
				"CRM Deal",
				linked_deal.parent,
				{
					"email": doc.email_id,
					"mobile_no": doc.mobile_no,
				},
			)


@frappe.whitelist()
def get_linked_deals(contact: str):
	"""The deals that list the contact and that the user can read, the last changed first."""

	if not frappe.has_permission("Contact", "read", contact):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	return frappe.get_list(
		"CRM Deal",
		filters=[["CRM Contacts", "contact", "=", contact]],
		fields=[
			"name",
			"organization",
			"organization.organization_logo as organization_logo",
			"currency",
			"deal_value",
			"status",
			"email",
			"mobile_no",
			"deal_owner",
			"deal_owner.full_name as deal_owner_name",
			"modified",
		],
		order_by="modified desc",
		distinct=True,
	)


@frappe.whitelist()
def create_new(contact: str, field: str, value: str):
	"""Create new email or phone for a contact"""
	if not frappe.has_permission("Contact", "write", contact):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	contact = frappe.get_cached_doc("Contact", contact)

	if field == "email":
		email = {"email_id": value, "is_primary": 1 if len(contact.email_ids) == 0 else 0}
		contact.append("email_ids", email)
	elif field in ("mobile_no", "phone"):
		mobile_no = {"phone": value, "is_primary_mobile_no": 1 if len(contact.phone_nos) == 0 else 0}
		contact.append("phone_nos", mobile_no)
	else:
		frappe.throw(_("Invalid field"))

	contact.save()
	return True


@frappe.whitelist()
def set_as_primary(contact: str, field: str, value: str):
	"""Set email or phone as primary for a contact"""
	if not frappe.has_permission("Contact", "write", contact):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	contact = frappe.get_doc("Contact", contact)

	if field == "email":
		for email in contact.email_ids:
			if email.email_id == value:
				email.is_primary = 1
			else:
				email.is_primary = 0
	elif field in ("mobile_no", "phone"):
		name = "is_primary_mobile_no" if field == "mobile_no" else "is_primary_phone"
		for phone in contact.phone_nos:
			if phone.phone == value:
				phone.set(name, 1)
			else:
				phone.set(name, 0)
	else:
		frappe.throw(_("Invalid field"))

	contact.save()
	return True


@frappe.whitelist()
def search_emails(txt: str):
	doctype = "Contact"
	meta = frappe.get_meta(doctype)
	filters = [["Contact", "email_id", "is", "set"]]

	if meta.get("fields", {"fieldname": "enabled", "fieldtype": "Check"}):
		filters.append([doctype, "enabled", "=", 1])
	if meta.get("fields", {"fieldname": "disabled", "fieldtype": "Check"}):
		filters.append([doctype, "disabled", "!=", 1])

	or_filters = []
	search_fields = ["full_name", "email_id", "name"]
	if txt:
		for f in search_fields:
			or_filters.append([doctype, f.strip(), "like", f"%{txt}%"])

	results = frappe.get_list(
		doctype,
		filters=filters,
		fields=search_fields,
		or_filters=or_filters,
		limit_start=0,
		limit_page_length=20,
		order_by="email_id, full_name, name",
		ignore_permissions=False,
		as_list=True,
		strict=False,
	)

	return results
