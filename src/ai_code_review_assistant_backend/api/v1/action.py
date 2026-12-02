from typing import List
from fastapi import APIRouter,HTTPException,status,Depends
from sqlalchemy.orm import Session

from ai_code_review_assistant_backend.api.v1.auth import get_current_user, verify_repo_access
from ai_code_review_assistant_backend.schemas.action import PendingActionDetailResponse,ActionResponse,ActionResolveRequest
from ai_code_review_assistant_backend.db.session import get_db
from ai_code_review_assistant_backend.services.approval_service import get_pending_actions,resolve_write_action
from ai_code_review_assistant_backend.db.models import WriteAction,ReviewFinding,PRReview,User

router=APIRouter(
  prefix='/actions',
  tags=['Human-in-the-Loop-Actions']
)


def _verify_action_access(action_id: int, current_user: User, db: Session) -> WriteAction:
  action = db.query(WriteAction).filter(WriteAction.id == action_id).first()
  if not action:
    raise HTTPException(
      status_code=status.HTTP_404_NOT_FOUND,
      detail=f"WriteAction with ID {action_id} not found.",
    )
  if action.finding_id is not None:
    finding = db.query(ReviewFinding).filter(ReviewFinding.id == action.finding_id).first()
    if finding:
      review = db.query(PRReview).filter(PRReview.id == finding.review_id).first()
      if review:
        verify_repo_access(repo_id=review.repo_id, current_user=current_user, db=db)
        return action
  if not current_user.is_superuser:
    raise HTTPException(
      status_code=status.HTTP_403_FORBIDDEN,
      detail="You do not have permission to access this action.",
    )
  return action


#1.GET /actions/pending - List all the actions awating for human review
@router.get('/pending',response_model=List[PendingActionDetailResponse])
def list_pending_actions(db:Session = Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  List all staged write actions currently awaiting for human review
  Includes the target file_path,line number,finding title and severity.
  """
  scoped_user_id = None if current_user.is_superuser else current_user.id
  return get_pending_actions(db=db, user_id=scoped_user_id)

#2.POST /actions/{action_id}/approve - Approve the staged action
@router.post('/{action_id}/approve',response_model=ActionResponse)
def approve_action(action_id:int,request:ActionResolveRequest,db:Session=Depends(get_db),current_user:User=Depends(get_current_user)):
  """
  Approved a staged code change
  Records who approved it (resolved_by) amd the approval timestamp.
  """
  _verify_action_access(action_id=action_id, current_user=current_user, db=db)
  try:
    updated_action=resolve_write_action(
      action_id=action_id,
      decision='APPROVED',
      resolved_by=request.resolved_by,
      db=db,
      comment=request.comment
    )
    return updated_action
  except Exception as e:
     error_msg = str(e)
     if "not found" in error_msg.lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=error_msg)
     raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

# 3.POST /actions/{action_id}/reject - Reject a staged action
@router.post("/{action_id}/reject", response_model=ActionResponse)
def reject_action(
    action_id: int,
    request: ActionResolveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Reject a staged code change.
    Prevents the patch from ever being applied.
    """
    _verify_action_access(action_id=action_id, current_user=current_user, db=db)
    try:
        updated_action = resolve_write_action(
            action_id=action_id,
            decision="REJECTED",
            resolved_by=request.resolved_by,
            db=db,
            comment=request.comment
        )
        return updated_action
    except ValueError as e:
        error_msg = str(e)
        if "not found" in error_msg.lower():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=error_msg)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg)

 #4.GET /action/{action_id} - View single action details
@router.get('/{action_id}',response_model=ActionResponse)
def get_action_detail(action_id:int,db:Session =Depends(get_db),current_user:User=Depends(get_current_user)):
   """
   Retreive the current status and details of a specific write action
   """

   return _verify_action_access(action_id=action_id, current_user=current_user, db=db)


  