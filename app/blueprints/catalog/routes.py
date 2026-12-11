import logging
from datetime import datetime, date
from flask import render_template, redirect, url_for, flash, request, jsonify, abort
from app.utils.helpers import flash_route_error

log = logging.getLogger(__name__)
from flask_login import login_required, current_user
from sqlalchemy.orm import joinedload, selectinload
from app.extensions import db
from app.blueprints.catalog import catalog_bp
from app.security.rbac import roles_required
from app.models.catalog import (
    ServiceType,
    ParcelCategory,
    PackagingType,
    RateCard,
    RateCardRule,
)
from app.models.organization import ServiceZone
from app.models.finance import Discount
from app.forms.catalog_forms import (
    ServiceTypeForm,
    ParcelCategoryForm,
    PackagingTypeForm,
    RateCardForm,
    RateCardRuleForm,
    DiscountForm,
)
from app.services.pricing_service import PricingService
from app.services.audit_service import log_audit
from app.utils.pagination import paginate

@catalog_bp.route("/rates", methods=["GET"])
@login_required
def rates():
    # The template reads service_type, both zones and rules|length for every
    # card. Without eager loading that is a rules query per card plus a
    # query per distinct service/zone (75 statements for 64 seeded cards);
    # joinedload folds the many-to-ones into the card query and selectinload
    # fetches every card's rules in one IN query.
    # Flat table in the template (no service/zone grouping to split).
    # id order added only for stable pages -- there was no ORDER BY before,
    # so the previous order was whatever the database returned. The
    # joinedloads are many-to-one, so LIMIT cannot cut a card in half, and
    # packaging/service levels below stay whole (small fixed reference lists).
    pg = paginate(
        RateCard.query.filter_by(is_deleted=False)
        .options(
            joinedload(RateCard.service_type),
            joinedload(RateCard.origin_zone),
            joinedload(RateCard.destination_zone),
            selectinload(RateCard.rules),
        )
        .order_by(RateCard.id.asc())
    )
    rate_cards = pg.items
    services = ServiceType.query.filter_by(is_deleted=False).all()
    packages = PackagingType.query.filter_by(is_deleted=False).all()
    categories = ParcelCategory.query.filter_by(is_deleted=False).all()
    return render_template(
        "catalog/rates.html",
        rate_cards=rate_cards,
        pagination=pg,
        services=services,
        packages=packages,
        categories=categories,
    )

@catalog_bp.route("/rate-cards/new", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def new_rate_card():
    form = RateCardForm()
    services = ServiceType.query.filter_by(is_deleted=False).all()
    zones = ServiceZone.query.filter_by(is_deleted=False).all()
    form.service_type_id.choices = [(s.id, s.name) for s in services]
    form.origin_zone_id.choices = [(z.id, f"{z.name} ({z.city})") for z in zones]
    form.destination_zone_id.choices = [(z.id, f"{z.name} ({z.city})") for z in zones]

    if form.validate_on_submit():
        card = RateCard(
            service_type_id=form.service_type_id.data,
            origin_zone_id=form.origin_zone_id.data,
            destination_zone_id=form.destination_zone_id.data,
            valid_from=form.valid_from.data,
            valid_until=form.valid_until.data,
            currency=form.currency.data.strip().upper(),
            created_by=current_user.id,
        )
        db.session.add(card)
        db.session.flush()
        log_audit("CREATE_RATE_CARD", "RateCard", card.id, user_id=current_user.id)
        db.session.commit()
        flash("Rate card created. Now add weight tier rules.", "success")
        return redirect(url_for("catalog.rate_card_detail", card_id=card.id))
    return render_template("catalog/rate_card_form.html", form=form)

@catalog_bp.route("/rate-cards/<int:card_id>", methods=["GET", "POST"])
@login_required
def rate_card_detail(card_id):
    card = (
        RateCard.query.filter_by(id=card_id, is_deleted=False)
        .options(
            joinedload(RateCard.service_type),
            joinedload(RateCard.origin_zone),
            joinedload(RateCard.destination_zone),
            selectinload(RateCard.rules),
        )
        .first_or_404()
    )
    rule_form = RateCardRuleForm()

    if request.method == "POST":
        if not (current_user.has_role("SUPER_ADMIN") or current_user.has_role("BRANCH_MANAGER")):
            abort(403)
        if rule_form.validate_on_submit():
            try:
                rule = RateCardRule(
                    rate_card_id=card.id,
                    min_weight_grams=rule_form.min_weight_grams.data,
                    max_weight_grams=rule_form.max_weight_grams.data,
                    base_fee_paisa=rule_form.base_fee_paisa.data,
                    extra_per_kg_paisa=rule_form.extra_per_kg_paisa.data or 0,
                    created_by=current_user.id,
                )
                db.session.add(rule)
                db.session.commit()
                flash("Weight pricing band added to rate card.", "success")
                return redirect(url_for("catalog.rate_card_detail", card_id=card.id))
            except Exception as e:
                flash_route_error(log, "add rate rule", e)

    return render_template("catalog/rate_card_detail.html", card=card, form=rule_form)

@catalog_bp.route("/calculator", methods=["GET", "POST"])
def calculator():
    services = ServiceType.query.filter_by(is_deleted=False).all()
    zones = ServiceZone.query.filter_by(is_deleted=False).all()
    packages = PackagingType.query.filter_by(is_deleted=False).all()

    quote_result = None
    error_message = None

    if request.method == "POST":
        try:
            service_type_id = int(request.form.get("service_type_id"))
            origin_zone_id = int(request.form.get("origin_zone_id"))
            dest_zone_id = int(request.form.get("destination_zone_id"))
            weight_grams = int(request.form.get("weight_grams", 500))
            pkg_id = request.form.get("packaging_type_id")
            packaging_type_id = int(pkg_id) if pkg_id else None
            raw_coupon = request.form.get("discount_code")
            coupon = raw_coupon.strip().upper() if isinstance(raw_coupon, str) and raw_coupon.strip() else None

            quote_result = PricingService.calculate_quote(
                service_type_id=service_type_id,
                origin_zone_id=origin_zone_id,
                destination_zone_id=dest_zone_id,
                weight_grams=weight_grams,
                packaging_type_id=packaging_type_id,
                discount_code=coupon,
            )
        except ValueError as ve:
            error_message = str(ve)
        except Exception:
            log.exception("rate calculator failed")
            error_message = "Unable to calculate rate right now. Please try again."

    return render_template(
        "catalog/calculator.html",
        services=services,
        zones=zones,
        packages=packages,
        quote=quote_result,
        error=error_message,
    )

@catalog_bp.route("/api/quote", methods=["POST"])
def quote_api():
    """Real-time JSON price calculation for booking wizard and frontend forms."""
    try:
        data = request.get_json(silent=True) or request.form or {}

        # 1. Validate Service Type
        service_raw = data.get("service_type_id")
        if not service_raw:
            return jsonify({"status": "error", "message": "Please select a delivery service type."}), 400
        try:
            service_type_id = int(service_raw)
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": "Invalid service type selected."}), 400

        # 2. Validate Origin Zone
        origin_raw = data.get("origin_zone_id")
        if not origin_raw:
            return jsonify({"status": "error", "message": "Please select an origin zone."}), 400
        try:
            origin_zone_id = int(origin_raw)
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": "Invalid origin zone selected."}), 400

        # 3. Validate Destination Zone
        dest_raw = data.get("destination_zone_id")
        if not dest_raw:
            return jsonify({"status": "error", "message": "Please select a destination zone."}), 400
        try:
            dest_zone_id = int(dest_raw)
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": "Invalid destination zone selected."}), 400

        # 4. Validate Weight
        weight_raw = data.get("weight_grams")
        try:
            weight_grams = int(weight_raw) if weight_raw not in (None, "") else 500
        except (ValueError, TypeError):
            return jsonify({"status": "error", "message": "Weight must be a valid number of grams."}), 400

        if weight_grams <= 0:
            return jsonify({"status": "error", "message": "Parcel weight must be greater than zero grams."}), 400

        # 5. Packaging Type (Optional)
        pkg_raw = data.get("packaging_type_id")
        packaging_type_id = None
        if pkg_raw not in (None, "", 0, "0"):
            try:
                pkg_val = int(pkg_raw)
                if pkg_val > 0:
                    packaging_type_id = pkg_val
            except (ValueError, TypeError):
                packaging_type_id = None

        # 6. Discount Code (Optional) - safely handles None, "", or missing key
        raw_discount = data.get("discount_code")
        coupon = raw_discount.strip().upper() if isinstance(raw_discount, str) and raw_discount.strip() else None

        quote = PricingService.calculate_quote(
            service_type_id=service_type_id,
            origin_zone_id=origin_zone_id,
            destination_zone_id=dest_zone_id,
            weight_grams=weight_grams,
            packaging_type_id=packaging_type_id,
            discount_code=coupon,
        )
        return jsonify({
            "status": "success",
            "quote": {
                "base_fee_pkr": quote["base_fee_paisa"] / 100.0,
                "packaging_fee_pkr": quote["packaging_fee_paisa"] / 100.0,
                "surcharge_pkr": quote.get("surcharge_paisa", 0) / 100.0,
                "surcharge_name": quote.get("surcharge_name"),
                "discount_pkr": quote["discount_paisa"] / 100.0,
                "tax_pkr": quote["tax_paisa"] / 100.0,
                "total_pkr": quote["total_paisa"] / 100.0,
                "currency": quote["currency"],
                "rate_card_id": quote["rate_card_id"],
                "rule_id": quote["rule_id"],
                "discount_code": quote.get("discount_code"),
                "discount_applied": quote.get("discount_applied", False),
                "discount_message": quote.get("discount_message"),
            }
        })
    except ValueError as ve:
        return jsonify({"status": "error", "message": str(ve)}), 400
    except Exception:
        log.exception("quote_api failed")
        return jsonify({"status": "error", "message": "Unable to calculate rate right now."}), 400


@catalog_bp.route("/quote.json", methods=["GET", "POST"])
def quote_json():
    """Live JSON quote endpoint accepting GET params or POST JSON."""
    data = request.get_json(silent=True) or request.args or {}
    try:
        quote = PricingService.calculate_quote(
            service_type_id=int(data.get("service_type_id", 0)),
            origin_zone_id=int(data.get("origin_zone_id", 0)),
            destination_zone_id=int(data.get("destination_zone_id", 0)),
            weight_grams=int(data.get("weight_grams") or 500),
            packaging_type_id=int(data["packaging_type_id"]) if data.get("packaging_type_id") else None,
            discount_code=(data.get("discount_code") or "").strip().upper() or None,
        )
        return jsonify({"status": "success", "quote": quote})
    except (ValueError, TypeError) as e:
        return jsonify({"status": "error", "message": str(e)}), 400


@catalog_bp.route("/surcharges", methods=["GET", "POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def surcharges():
    from app.models.catalog import SeasonalSurcharge
    from app.utils.helpers import pkr_to_paisa

    services = ServiceType.query.filter_by(is_deleted=False).all()
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        stype = (request.form.get("surcharge_type") or "PERCENTAGE").strip().upper()
        try:
            vf = date.fromisoformat(request.form.get("valid_from", ""))
            vu = date.fromisoformat(request.form.get("valid_until", ""))
            raw_val = request.form.get("value", "0")
            val_int = pkr_to_paisa(raw_val) if stype == "FIXED" else int(float(raw_val) * 100)
            if not name or val_int <= 0 or vu < vf:
                raise ValueError("Provide valid surcharge name, positive value, and valid date range.")
            svc_id = request.form.get("service_type_id", type=int) or None
            s = SeasonalSurcharge(
                name=name[:100],
                valid_from=vf,
                valid_until=vu,
                surcharge_type=stype,
                value=val_int,
                applies_to_service_type_id=svc_id,
                is_active=True,
                created_by=current_user.id,
            )
            db.session.add(s)
            db.session.commit()
            flash(f"Seasonal surcharge '{name}' saved.", "success")
            return redirect(url_for("catalog.surcharges"))
        except Exception as e:
            flash_route_error(log, "save surcharge", e)

    # Template reads s.service_type.name per row.
    pg = paginate(
        SeasonalSurcharge.query.filter_by(is_deleted=False)
        .options(joinedload(SeasonalSurcharge.service_type))
        .order_by(SeasonalSurcharge.valid_from.desc(), SeasonalSurcharge.id.desc())
    )
    return render_template("catalog/surcharges.html", surcharges=pg.items, pagination=pg, services=services)


@catalog_bp.route("/surcharges/<int:surcharge_id>/toggle", methods=["POST"])
@login_required
@roles_required("SUPER_ADMIN", "BRANCH_MANAGER")
def toggle_surcharge(surcharge_id):
    from app.models.catalog import SeasonalSurcharge

    s = SeasonalSurcharge.query.filter_by(id=surcharge_id, is_deleted=False).first_or_404()
    s.is_active = not s.is_active
    db.session.commit()
    flash(f"Surcharge '{s.name}' {'enabled' if s.is_active else 'disabled'}.", "info")
    return redirect(url_for("catalog.surcharges"))
